"""Carregamento de variáveis de ambiente e leitura segura de passphrase (.env)."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_PASSPHRASE_ENV_VAR = "ANIME_CRYPTO_PASSPHRASE"


class EnvError(RuntimeError):
    """Erro relacionado à configuração de variáveis de ambiente ou credenciais."""


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Lê um arquivo .env simples no formato CHAVE=VALOR sem dependências externas."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]

        values[key] = value

    return values


def get_env_value(
    var_name: str,
    env_file: Path | None = None,
) -> str | None:
    """Obtém o valor de uma variável priorizando os.environ sobre o arquivo .env."""
    if var_name in os.environ and os.environ[var_name] != "":
        return os.environ[var_name]

    if env_file is not None:
        file_values = parse_env_file(env_file)
        if var_name in file_values and file_values[var_name] != "":
            return file_values[var_name]

    return None


def get_passphrase(
    env_var: str = DEFAULT_PASSPHRASE_ENV_VAR,
    env_file: Path | None = None,
) -> str:
    """Retorna a passphrase configurada ou lança EnvError com instrução clara."""
    passphrase = get_env_value(env_var, env_file=env_file)
    if not passphrase:
        dica_env = f" ou defina no arquivo '{env_file}'" if env_file else ""
        raise EnvError(
            f"Variável de ambiente '{env_var}' não definida ou vazia. "
            f"Exporte '{env_var}' no ambiente{dica_env} (veja .env.example)."
        )

    if "\n" in passphrase or "\r" in passphrase:
        raise EnvError(
            f"A passphrase em '{env_var}' não pode conter quebras de linha."
        )

    return passphrase
