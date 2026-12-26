"""Leitura, validação e rotação/arquivamento do JSON de configuração."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_OUTPUT_DIR_NAME = Path("02_upload_google_drive") / "entrada"


class ConfigError(ValueError):
    """Erro de leitura ou validação do arquivo JSON de configuração."""


@dataclass
class BatchConfig:
    """Configuração carregada do JSON de entrada."""

    config_path: Path
    pasta_saida: Path
    pastas: list[Path]
    raw_data: dict[str, Any] = field(default_factory=dict)


def _atomic_write_json(target_path: Path, data: dict[str, Any]) -> None:
    """Escreve JSON de forma atômica (arquivo temporário no mesmo diretório + replace)."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _resolve_path(raw_path: str, base_dir: Path) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path


def load_batch_config(config_path: Path, repo_root: Path) -> BatchConfig:
    """Carrega e valida o arquivo JSON de entrada do Módulo 1."""
    if not config_path.is_file():
        raise ConfigError(
            f"Arquivo de configuração não encontrado: '{config_path}'. "
            "Copie 'config/pastas.example.json' para 'config/pastas.json' e preencha os caminhos."
        )

    try:
        raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"JSON inválido em '{config_path}' (linha {exc.lineno}, coluna {exc.colno}): {exc.msg}"
        ) from exc

    if not isinstance(raw_data, dict):
        raise ConfigError(
            f"O arquivo '{config_path}' deve conter um objeto JSON na raiz (ex.: {{\"pastas\": [...]}})."
        )

    if "pastas" not in raw_data:
        raise ConfigError(f"Campo obrigatório 'pastas' ausente em '{config_path}'.")

    raw_pastas = raw_data["pastas"]
    if not isinstance(raw_pastas, list):
        raise ConfigError(f"O campo 'pastas' em '{config_path}' deve ser uma lista de caminhos.")

    pastas: list[Path] = []
    for index, item in enumerate(raw_pastas):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"Entrada inválida em 'pastas[{index}]' no arquivo '{config_path}': "
                "esperada uma string não vazia com o caminho da pasta."
            )
        pastas.append(_resolve_path(item.strip(), repo_root))

    raw_output = raw_data.get("pasta_saida")
    if raw_output is None or (isinstance(raw_output, str) and not raw_output.strip()):
        pasta_saida = repo_root / DEFAULT_OUTPUT_DIR_NAME
    elif isinstance(raw_output, str):
        pasta_saida = _resolve_path(raw_output.strip(), repo_root)
    else:
        raise ConfigError(
            f"O campo 'pasta_saida' em '{config_path}' deve ser uma string ou nulo."
        )

    return BatchConfig(
        config_path=config_path,
        pasta_saida=pasta_saida,
        pastas=pastas,
        raw_data=raw_data,
    )


def arquivar_e_resetar_config(
    batch_config: BatchConfig,
    historico_dir: Path | None = None,
    agora: datetime | None = None,
) -> Path:
    """Salva uma cópia com timestamp do JSON atual e recria o JSON ativo com 'pastas': []."""
    destino_historico = historico_dir or (batch_config.config_path.parent / "historico")
    destino_historico.mkdir(parents=True, exist_ok=True)

    timestamp = (agora or datetime.now().astimezone()).strftime("%Y-%m-%d_%H-%M-%S")
    stem = batch_config.config_path.stem

    arquivo_historico = destino_historico / f"{stem}_{timestamp}.json"
    contador = 1
    while arquivo_historico.exists():
        arquivo_historico = destino_historico / f"{stem}_{timestamp}_{contador:02d}.json"
        contador += 1

    # Primeiro grava o histórico atomicamente para nunca perder o registro em caso de falha.
    _atomic_write_json(arquivo_historico, batch_config.raw_data)

    # Depois recria o JSON ativo preservando outras configurações (ex.: pasta_saida) e zerando pastas.
    novo_conteudo = dict(batch_config.raw_data)
    novo_conteudo["pastas"] = []
    _atomic_write_json(batch_config.config_path, novo_conteudo)

    return arquivo_historico
