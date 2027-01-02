"""Pipeline do Módulo 1: empacota pastas ou arquivos únicos em .tar puro e criptografa via GPG em streaming."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import IO

CHUNK_SIZE = 1024 * 1024  # 1 MiB
STAGING_DIR_NAME = ".em_andamento"
ENCRYPTION_ALGORITHM = "GPG-AES256-SYMMETRIC-UNCOMPRESSED"
META_SCHEMA_VERSION = 1


class ItemStatus(str, Enum):
    SUCESSO = "sucesso"
    PULADO = "pulado"
    SIMULADO = "simulado"
    ERRO = "erro"


@dataclass
class ItemResult:
    origem: Path
    status: ItemStatus
    nome_saida: str | None = None
    arquivo_criptografado: Path | None = None
    arquivo_meta: Path | None = None
    tamanho_original_bytes: int = 0
    tamanho_criptografado_bytes: int = 0
    sha256: str | None = None
    md5: str | None = None
    mensagem: str = ""


@dataclass
class BatchSummary:
    resultados: list[ItemResult] = field(default_factory=list)
    arquivo_historico_json: Path | None = None

    @property
    def sucessos(self) -> list[ItemResult]:
        return [r for r in self.resultados if r.status == ItemStatus.SUCESSO]

    @property
    def pulados(self) -> list[ItemResult]:
        return [r for r in self.resultados if r.status == ItemStatus.PULADO]

    @property
    def simulados(self) -> list[ItemResult]:
        return [r for r in self.resultados if r.status == ItemStatus.SIMULADO]

    @property
    def erros(self) -> list[ItemResult]:
        return [r for r in self.resultados if r.status == ItemStatus.ERRO]

    @property
    def teve_erros(self) -> bool:
        return len(self.erros) > 0


def format_bytes(num_bytes: int) -> str:
    """Formata bytes em unidade legível (B, KB, MB, GB, TB)."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def verificar_dependencias_cli() -> None:
    """Garante que os binários 'tar' e 'gpg' estão disponíveis no PATH."""
    faltando = [cmd for cmd in ("tar", "gpg") if shutil.which(cmd) is None]
    if faltando:
        raise RuntimeError(
            f"Dependência(s) externa(s) não encontrada(s) no PATH: {', '.join(faltando)}."
        )


@lru_cache(maxsize=1)
def _suporta_tar_sort_name() -> bool:
    """Verifica se o binário 'tar' disponível suporta --sort=name (GNU tar >= 1.28)."""
    try:
        proc = subprocess.run(
            ["tar", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return "--sort=" in (proc.stdout + proc.stderr)
    except OSError:
        return False


def _nome_base_candidato(origem: Path) -> str:
    """Retorna o nome-base padrão para saída (.stem para arquivo único, .name para pasta)."""
    if origem.is_file() and origem.stem:
        return origem.stem
    return origem.name


def _calcular_estatisticas_origem(origem: Path) -> tuple[int, int]:
    """Calcula tamanho total em bytes e contagem de arquivos da pasta ou arquivo único."""
    if origem.is_file():
        try:
            stat_info = origem.lstat()
        except OSError as exc:
            raise OSError(f"Não foi possível ler '{origem}': {exc}") from exc
        return stat_info.st_size, 1

    tamanho_total = 0
    total_arquivos = 0
    for root, _dirs, files in os.walk(origem):
        root_path = Path(root)
        for filename in files:
            file_path = root_path / filename
            try:
                stat_info = file_path.lstat()
            except OSError as exc:
                raise OSError(f"Não foi possível ler '{file_path}': {exc}") from exc
            tamanho_total += stat_info.st_size
            total_arquivos += 1
    return tamanho_total, total_arquivos


def _calcular_estatisticas_pasta(pasta: Path) -> tuple[int, int]:
    """Alias retrocompatível para _calcular_estatisticas_origem."""
    return _calcular_estatisticas_origem(pasta)


def _indexar_saida_existente(pasta_saida: Path) -> tuple[dict[str, str], set[str]]:
    """Mapeia origens já empacotadas e nomes-base já ocupados em pasta_saida."""
    por_origem: dict[str, str] = {}
    nomes_ocupados: set[str] = set()

    if not pasta_saida.is_dir():
        return por_origem, nomes_ocupados

    for entry in pasta_saida.iterdir():
        if entry.name == STAGING_DIR_NAME:
            continue
        if entry.name.endswith(".tar.gpg"):
            nomes_ocupados.add(entry.name[: -len(".tar.gpg")])
        elif entry.name.endswith(".meta.json"):
            base = entry.name[: -len(".meta.json")]
            nomes_ocupados.add(base)
            try:
                meta = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            origem_meta = meta.get("caminho_origem")
            arquivo_meta = meta.get("arquivo_criptografado")
            if isinstance(origem_meta, str) and isinstance(arquivo_meta, str):
                caminho_gpg = pasta_saida / arquivo_meta
                if caminho_gpg.is_file():
                    por_origem[origem_meta] = base

    return por_origem, nomes_ocupados


def _resolver_nome_saida(
    origem_canonica: Path,
    basename_counts: Counter[str],
    por_origem: dict[str, str],
    nomes_ocupados: set[str],
) -> tuple[str, bool]:
    """Define o nome-base do arquivo de saída e indica se a origem já existe pronta.

    Retorna (nome_base, ja_existe_mesma_origem).
    """
    origem_str = str(origem_canonica)
    if origem_str in por_origem:
        return por_origem[origem_str], True

    candidato = _nome_base_candidato(origem_canonica)
    precisa_desambiguar = basename_counts[candidato] > 1 or candidato in nomes_ocupados
    if not precisa_desambiguar:
        return candidato, False

    digest = hashlib.sha256(origem_str.encode("utf-8")).hexdigest()
    for tamanho_hash in (8, 12, 16, 32):
        nome_com_hash = f"{candidato}__{digest[:tamanho_hash]}"
        if nome_com_hash not in nomes_ocupados:
            return nome_com_hash, False

    return f"{candidato}__{uuid.uuid4().hex[:8]}", False


def _drain_stream(stream: IO[bytes] | None, target: list[bytes]) -> None:
    if stream is None:
        return
    try:
        while True:
            data = stream.read(8192)
            if not data:
                break
            target.append(data)
    finally:
        stream.close()


def _empacotar_e_criptografar_pasta(
    origem: Path,
    pasta_saida: Path,
    nome_saida: str,
    passphrase: str,
    logger: logging.Logger,
) -> ItemResult:
    """Executa tar puro | gpg AES-256 em streaming, calcula SHA-256 e grava atomicamente."""
    eh_arquivo = origem.is_file()
    tamanho_original, total_arquivos = _calcular_estatisticas_origem(origem)

    pasta_saida.mkdir(parents=True, exist_ok=True)
    staging_dir = pasta_saida / STAGING_DIR_NAME
    staging_dir.mkdir(parents=True, exist_ok=True)

    run_token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_gpg = staging_dir / f"{nome_saida}.tar.gpg.{run_token}.tmp"
    tmp_meta = staging_dir / f"{nome_saida}.meta.json.{run_token}.tmp"

    final_gpg = pasta_saida / f"{nome_saida}.tar.gpg"
    final_meta = pasta_saida / f"{nome_saida}.meta.json"

    r_fd, w_fd = os.pipe()
    tar_proc: subprocess.Popen[bytes] | None = None
    gpg_proc: subprocess.Popen[bytes] | None = None
    tar_stderr_chunks: list[bytes] = []
    gpg_stderr_chunks: list[bytes] = []
    tar_stderr_thread: threading.Thread | None = None
    gpg_stderr_thread: threading.Thread | None = None

    hasher = hashlib.sha256()
    md5_hasher = hashlib.md5()
    tamanho_criptografado = 0

    try:
        tar_cmd = ["tar"]
        if _suporta_tar_sort_name():
            tar_cmd.append("--sort=name")
        tar_cmd.extend(
            [
                "-C",
                str(origem.parent),
                "-cf",
                "-",
                "--",
                origem.name,
            ]
        )
        gpg_cmd = [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--symmetric",
            "--cipher-algo",
            "AES256",
            "-z",
            "0",
            "--passphrase-fd",
            str(r_fd),
            "--output",
            "-",
        ]

        logger.debug("Executando tar: %s", tar_cmd)
        tar_proc = subprocess.Popen(
            tar_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        gpg_proc = subprocess.Popen(
            gpg_cmd,
            stdin=tar_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(r_fd,),
        )

        # Fecha os descritores que pertencem apenas aos filhos.
        if tar_proc.stdout is not None:
            tar_proc.stdout.close()
        os.close(r_fd)
        r_fd = -1

        # Envia a passphrase ao GPG pelo pipe dedicado e fecha em seguida.
        try:
            with os.fdopen(w_fd, "wb") as pass_writer:
                w_fd = -1
                pass_writer.write(passphrase.encode("utf-8") + b"\n")
                pass_writer.flush()
        except BrokenPipeError:
            pass

        # Drena stderr de ambos em paralelo para evitar deadlock em saídas longas.
        tar_stderr_thread = threading.Thread(
            target=_drain_stream,
            args=(tar_proc.stderr, tar_stderr_chunks),
            daemon=True,
        )
        gpg_stderr_thread = threading.Thread(
            target=_drain_stream,
            args=(gpg_proc.stderr, gpg_stderr_chunks),
            daemon=True,
        )
        tar_stderr_thread.start()
        gpg_stderr_thread.start()

        assert gpg_proc.stdout is not None
        with open(tmp_gpg, "wb") as out_handle:
            while True:
                chunk = gpg_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                md5_hasher.update(chunk)
                out_handle.write(chunk)
                tamanho_criptografado += len(chunk)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        gpg_proc.stdout.close()

        gpg_rc = gpg_proc.wait()
        tar_rc = tar_proc.wait()
        tar_stderr_thread.join(timeout=5)
        gpg_stderr_thread.join(timeout=5)

        if tar_rc != 0:
            tar_err = b"".join(tar_stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"tar falhou (código {tar_rc}): {tar_err or 'sem detalhes'}")

        if gpg_rc != 0:
            gpg_err = b"".join(gpg_stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gpg falhou (código {gpg_rc}): {gpg_err or 'sem detalhes'}")

        if tamanho_criptografado == 0:
            raise RuntimeError("Arquivo criptografado gerado está vazio (0 bytes).")

        sha256_hex = hasher.hexdigest()
        md5_hex = md5_hasher.hexdigest()
        metadata = {
            "versao_schema": META_SCHEMA_VERSION,
            "tipo_origem": "arquivo" if eh_arquivo else "pasta",
            "nome_pasta": _nome_base_candidato(origem),
            "arquivo_criptografado": final_gpg.name,
            "caminho_origem": str(origem),
            "tamanho_original_bytes": tamanho_original,
            "total_arquivos": total_arquivos,
            "tamanho_criptografado_bytes": tamanho_criptografado,
            "sha256_criptografado": sha256_hex,
            "md5_criptografado": md5_hex,
            "algoritmo_criptografia": ENCRYPTION_ALGORITHM,
            "criado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

        with open(tmp_meta, "w", encoding="utf-8") as meta_handle:
            json.dump(metadata, meta_handle, indent=2, ensure_ascii=False)
            meta_handle.write("\n")
            meta_handle.flush()
            os.fsync(meta_handle.fileno())

        # Move primeiro o .tar.gpg e por último o .meta.json (sinalização atômica de conclusão).
        os.replace(tmp_gpg, final_gpg)
        os.replace(tmp_meta, final_meta)

        return ItemResult(
            origem=origem,
            status=ItemStatus.SUCESSO,
            nome_saida=nome_saida,
            arquivo_criptografado=final_gpg,
            arquivo_meta=final_meta,
            tamanho_original_bytes=tamanho_original,
            tamanho_criptografado_bytes=tamanho_criptografado,
            sha256=sha256_hex,
            md5=md5_hex,
            mensagem="Empacotado e criptografado com sucesso.",
        )

    except BaseException:
        for proc in (gpg_proc, tar_proc):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
        tmp_gpg.unlink(missing_ok=True)
        tmp_meta.unlink(missing_ok=True)
        raise

    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)
        try:
            if staging_dir.is_dir() and not any(staging_dir.iterdir()):
                staging_dir.rmdir()
        except OSError:
            pass


def executar_lote(
    pastas: list[Path],
    pasta_saida: Path,
    passphrase: str | None,
    *,
    force: bool = False,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> BatchSummary:
    """Processa sequencialmente todas as pastas do lote."""
    log = logger or logging.getLogger("reencoding_animes")
    summary = BatchSummary()

    if not dry_run:
        verificar_dependencias_cli()
        if not passphrase:
            raise RuntimeError("Passphrase obrigatória quando não está em modo --dry-run.")

    # Normaliza e remove duplicatas exatas na mesma lista preservando a ordem.
    caminhos_unicos: list[Path] = []
    vistos: set[str] = set()
    for pasta in pastas:
        canonico = pasta.expanduser().resolve(strict=False)
        chave = str(canonico)
        if chave in vistos:
            log.warning("Caminho duplicado ignorado na lista de entrada: %s", canonico)
            continue
        vistos.add(chave)
        caminhos_unicos.append(canonico)

    basename_counts = Counter(_nome_base_candidato(p) for p in caminhos_unicos if p.name)
    por_origem, nomes_ocupados = _indexar_saida_existente(pasta_saida)

    total = len(caminhos_unicos)
    for indice, origem in enumerate(caminhos_unicos, start=1):
        prefixo = f"[{indice}/{total}]"

        if not origem.exists():
            msg = f"Caminho não encontrado: {origem}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(ItemResult(origem=origem, status=ItemStatus.ERRO, mensagem=msg))
            continue

        if not (origem.is_dir() or origem.is_file()):
            msg = f"O caminho informado não é uma pasta nem um arquivo regular: {origem}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(ItemResult(origem=origem, status=ItemStatus.ERRO, mensagem=msg))
            continue

        if not origem.name or origem == origem.parent:
            msg = f"Caminho raiz não pode ser empacotado: {origem}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(ItemResult(origem=origem, status=ItemStatus.ERRO, mensagem=msg))
            continue

        if origem.is_dir() and not os.access(origem, os.R_OK | os.X_OK):
            msg = f"Sem permissão de leitura na pasta: {origem}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(ItemResult(origem=origem, status=ItemStatus.ERRO, mensagem=msg))
            continue

        if origem.is_file() and not os.access(origem, os.R_OK):
            msg = f"Sem permissão de leitura no arquivo: {origem}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(ItemResult(origem=origem, status=ItemStatus.ERRO, mensagem=msg))
            continue

        nome_saida, ja_existe = _resolver_nome_saida(
            origem,
            basename_counts=basename_counts,
            por_origem=por_origem,
            nomes_ocupados=nomes_ocupados,
        )

        if ja_existe and not force:
            msg = f"Já empacotado anteriormente em '{nome_saida}.tar.gpg' (use --force para refazer)."
            log.info("%s PULADO: %s — %s", prefixo, origem, msg)
            summary.resultados.append(
                ItemResult(
                    origem=origem,
                    status=ItemStatus.PULADO,
                    nome_saida=nome_saida,
                    arquivo_criptografado=pasta_saida / f"{nome_saida}.tar.gpg",
                    arquivo_meta=pasta_saida / f"{nome_saida}.meta.json",
                    mensagem=msg,
                )
            )
            continue

        nomes_ocupados.add(nome_saida)

        if dry_run:
            acao = "SOBRESCREVERIA" if (ja_existe and force) else "EMPACOTARIA"
            log.info(
                "%s [DRY-RUN] %s '%s' -> '%s'",
                prefixo,
                acao,
                origem,
                pasta_saida / f"{nome_saida}.tar.gpg",
            )
            summary.resultados.append(
                ItemResult(
                    origem=origem,
                    status=ItemStatus.SIMULADO,
                    nome_saida=nome_saida,
                    arquivo_criptografado=pasta_saida / f"{nome_saida}.tar.gpg",
                    arquivo_meta=pasta_saida / f"{nome_saida}.meta.json",
                    mensagem=f"Simulação: {acao.lower()} com sucesso.",
                )
            )
            continue

        log.info("%s Empacotando e criptografando '%s' -> '%s.tar.gpg'...", prefixo, origem, nome_saida)
        try:
            assert passphrase is not None
            resultado = _empacotar_e_criptografar_pasta(
                origem=origem,
                pasta_saida=pasta_saida,
                nome_saida=nome_saida,
                passphrase=passphrase,
                logger=log,
            )
            por_origem[str(origem)] = nome_saida
            log.info(
                "%s OK: %s (%s -> %s | SHA-256: %s)",
                prefixo,
                resultado.arquivo_criptografado.name if resultado.arquivo_criptografado else nome_saida,
                format_bytes(resultado.tamanho_original_bytes),
                format_bytes(resultado.tamanho_criptografado_bytes),
                (resultado.sha256 or "")[:16] + "...",
            )
            summary.resultados.append(resultado)
        except Exception as exc:
            msg = f"Falha ao empacotar/criptografar '{origem}': {exc}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(
                ItemResult(
                    origem=origem,
                    status=ItemStatus.ERRO,
                    nome_saida=nome_saida,
                    mensagem=msg,
                )
            )

    return summary
