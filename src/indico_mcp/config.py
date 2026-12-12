"""
Multi-instance configuration loader.

Supports two env var patterns:

  Multi-instance:
    INDICO_INSTANCES=cern,su
    INDICO_DEFAULT=su
    INDICO_CERN_URL=https://indico.cern.ch
    INDICO_CERN_TOKEN=indp_xxx
    INDICO_SU_URL=https://indico.fysik.su.se
    INDICO_SU_TOKEN=indp_yyy
    INDICO_SU_ROOM_LOCATIONS=AlbaNova,Albano Building 3,Fysikum

  Single-instance shorthand:
    INDICO_BASE_URL=https://indico.cern.ch
    INDICO_TOKEN=indp_xxx          # optional for public instances
    INDICO_ROOM_LOCATIONS=Main Building,Building 40

Room location names are the site names configured in Indico's room booking module.
They seed the discover_rooms tool and are used as fallback when no rooms cache exists.
Run discover_rooms once to build a full catalogue; after that the cache is used instead.
"""

import math
import os
import re
from dataclasses import dataclass, field

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Seconds one Indico request may take in all (INDICO_REQUEST_TIMEOUT): a read
# with its retry and whole body, or a download with its whole body. A cold
# export of a large category on indico.cern.ch takes about 20-30 s.
DEFAULT_REQUEST_TIMEOUT = 60.0


def _request_timeout() -> float:
    raw = os.getenv("INDICO_REQUEST_TIMEOUT") or ""
    if not raw.strip():
        return DEFAULT_REQUEST_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        msg = (
            f"INDICO_REQUEST_TIMEOUT='{raw}' is not a positive number of seconds "
            f"(the default is {DEFAULT_REQUEST_TIMEOUT:g})."
        )
        raise ValueError(msg)
    return value


@dataclass
class InstanceConfig:
    """Connection settings for one configured Indico instance."""

    name: str
    base_url: str
    token: str | None
    room_locations: list[str] = field(default_factory=list)
    # The environment variable the token is read from, for error hints.
    token_env: str = "INDICO_TOKEN"


def _parse_locations(value: str) -> list[str]:
    return [loc.strip() for loc in value.split(",") if loc.strip()]


class Config:
    """The Indico instances configured through INDICO_* environment variables."""

    def __init__(self) -> None:
        """Read the configuration from the environment."""
        self._instances: dict[str, InstanceConfig] = {}
        self._default: str = ""
        self._load()
        self.request_timeout = _request_timeout()

    def _load(self) -> None:
        instances_env = os.getenv("INDICO_INSTANCES")

        if instances_env:
            # Multi-instance mode
            names = [n.strip() for n in instances_env.split(",") if n.strip()]
            for name in names:
                if not _SAFE_NAME_RE.match(name):
                    msg = (
                        f"Instance name '{name}' is invalid. "
                        "Names must contain only letters, digits, hyphens, and underscores."
                    )
                    raise ValueError(msg)
                prefix = f"INDICO_{name.upper()}_"
                url = os.getenv(f"{prefix}URL")
                if not url:
                    msg = f"INDICO_INSTANCES lists '{name}' but {prefix}URL is not set"
                    raise ValueError(msg)
                token_env = f"{prefix}TOKEN"
                token = os.getenv(token_env)
                room_locations = _parse_locations(
                    os.getenv(f"{prefix}ROOM_LOCATIONS", "")
                )
                self._instances[name] = InstanceConfig(
                    name=name,
                    base_url=url.rstrip("/"),
                    token=token,
                    room_locations=room_locations,
                    token_env=token_env,
                )

            default = os.getenv("INDICO_DEFAULT", names[0])
            if default not in self._instances:
                msg = f"INDICO_DEFAULT='{default}' is not in INDICO_INSTANCES={instances_env}"
                raise ValueError(msg)
            self._default = default
        else:
            # Single-instance shorthand
            url = os.getenv("INDICO_BASE_URL")
            if not url:
                msg = (
                    "Set INDICO_BASE_URL (and optionally INDICO_TOKEN) or use "
                    "INDICO_INSTANCES for multi-instance configuration."
                )
                raise ValueError(msg)
            token = os.getenv("INDICO_TOKEN")
            room_locations = _parse_locations(os.getenv("INDICO_ROOM_LOCATIONS", ""))
            self._instances["default"] = InstanceConfig(
                name="default",
                base_url=url.rstrip("/"),
                token=token,
                room_locations=room_locations,
            )
            self._default = "default"

    def get(self, name: str | None = None) -> InstanceConfig:
        """Return the named instance, or the default one if ``name`` is None."""
        key = name or self._default
        if key not in self._instances:
            available = ", ".join(self._instances)
            msg = (
                f"Unknown instance '{key}'. Available: {available}. "
                f"Use one of these names or omit instance to use default '{self._default}'."
            )
            raise ValueError(msg)
        return self._instances[key]

    @property
    def instance_names(self) -> list[str]:
        """Names of all configured instances."""
        return list(self._instances)

    @property
    def default_name(self) -> str:
        """Name of the instance used when a tool is given none."""
        return self._default
