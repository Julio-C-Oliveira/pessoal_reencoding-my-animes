"""Configuração padronizada de logging para os módulos do repositório."""

from __future__ import annotations

import logging
import os
import sys
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def configure_timezone(tz_name: str | None) -> str | None:
    """Aplica fuso horário (ex.: 'America/Sao_Paulo') ao processo atual (logs e datetime local).

    Retorna o nome aplicado ou None se mantido o fuso padrão do sistema.
    """
    if not tz_name:
        return None
    cleaned = tz_name.strip()
    if not cleaned or cleaned.lower() == "local":
        return None
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None
    os.environ["TZ"] = cleaned
    if hasattr(time, "tzset"):
        time.tzset()
    return cleaned


def setup_logging(verbose: bool = False, timezone: str | None = None) -> logging.Logger:
    """Configura e retorna o logger raiz do pipeline."""
    configure_timezone(timezone)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    return logging.getLogger("reencoding_animes")
