"""Lógica de limpeza local segura com reconfirmação no Google Drive e registro permanente."""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from shared.registry import UploadRegistry


class CleanupItemStatus(str, Enum):
    SIMULADO = "simulado"
    LIMPO = "limpo"
    JA_LIMPO = "ja_limpo"
    BLOQUEADO_DRIVE = "bloqueado_drive"
    CANCELADO = "cancelado"
    ERRO = "erro"


@dataclass
class CleanupCandidate:
    arquivo_tar: str
    nome_pasta: str
    drive_file_id: str
    pasta_remota: str
    md5_tar: str
    tamanho_tar_esperado: int
    caminho_tar_local: Path | None
    tar_existe: bool
    tar_bytes_local: int
    caminho_origem: Path | None
    origem_existe: bool
    origem_bytes_local: int
    caminho_meta_local: Path | None

    @property
    def total_a_liberar_bytes(self) -> int:
        return self.tar_bytes_local + self.origem_bytes_local


@dataclass
class CleanupItemResult:
    arquivo_tar: str
    status: CleanupItemStatus
    espaco_liberado_bytes: int = 0
    tar_removido: bool = False
    origem_removida: bool = False
    mensagem: str = ""


@dataclass
class CleanupSummary:
    resultados: list[CleanupItemResult] = field(default_factory=list)
    ja_limpos_anteriormente: int = 0
    sincronizados_de_enviados: int = 0

    @property
    def limpos(self) -> list[CleanupItemResult]:
        return [r for r in self.resultados if r.status == CleanupItemStatus.LIMPO]

    @property
    def simulados(self) -> list[CleanupItemResult]:
        return [r for r in self.resultados if r.status == CleanupItemStatus.SIMULADO]

    @property
    def bloqueados(self) -> list[CleanupItemResult]:
        return [r for r in self.resultados if r.status == CleanupItemStatus.BLOQUEADO_DRIVE]

    @property
    def erros(self) -> list[CleanupItemResult]:
        return [r for r in self.resultados if r.status == CleanupItemStatus.ERRO]

    @property
    def cancelados(self) -> list[CleanupItemResult]:
        return [r for r in self.resultados if r.status == CleanupItemStatus.CANCELADO]

    @property
    def total_liberado_bytes(self) -> int:
        return sum(r.espaco_liberado_bytes for r in self.limpos)

    @property
    def teve_falhas(self) -> bool:
        return len(self.bloqueados) > 0 or len(self.erros) > 0


def format_bytes(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _calcular_tamanho_origem(origem: Path) -> int:
    if origem.is_file():
        try:
            return origem.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(origem):
        root_path = Path(root)
        for fname in files:
            try:
                total += (root_path / fname).lstat().st_size
            except OSError:
                pass
    return total


def _validar_origem_segura_para_remocao(origem: Path, repo_root: Path) -> tuple[bool, str]:
    """Impede remoção acidental de caminhos críticos (/, $HOME, repositório ou symlink)."""
    if origem.is_symlink():
        return False, f"Caminho de origem é um link simbólico (recusado por segurança): {origem}"

    try:
        resolvido = origem.resolve(strict=True)
    except OSError as exc:
        return False, f"Não foi possível resolver caminho de origem '{origem}': {exc}"

    if not (resolvido.is_dir() or resolvido.is_file()):
        return False, f"Caminho de origem não é uma pasta nem arquivo regular: {resolvido}"

    repo_resolved = repo_root.resolve()
    proibidos = {Path("/"), Path.home().resolve(), repo_resolved}
    if resolvido in proibidos:
        return False, f"Caminho protegido não pode ser removido: {resolvido}"

    # Também impede apagar qualquer diretório-pai ou arquivo dentro do próprio repositório.
    if resolvido in repo_resolved.parents:
        return False, f"Caminho é diretório-pai do repositório (recusado por segurança): {resolvido}"
    if repo_resolved in resolvido.parents:
        return False, f"Caminho está dentro do repositório (recusado por segurança): {resolvido}"

    return True, "OK"


def _arquivar_meta(meta_path: Path | None, pasta_metas_arquivo: Path) -> str | None:
    if meta_path is None or not meta_path.is_file():
        return None
    pasta_metas_arquivo.mkdir(parents=True, exist_ok=True)
    destino = pasta_metas_arquivo / meta_path.name
    if meta_path.resolve() == destino.resolve():
        return str(destino)
    try:
        os.replace(meta_path, destino)
    except OSError:
        shutil.move(str(meta_path), str(destino))
    return str(destino)


def executar_limpeza(
    registry_path: Path,
    pasta_enviados: Path,
    pasta_metas_arquivo: Path,
    repo_root: Path,
    *,
    client: Any = None,
    verificar_drive: bool = True,
    executar: bool = False,
    confirmar_fn: Callable[[list[CleanupCandidate]], bool] | None = None,
    apenas: list[str] | None = None,
    logger: logging.Logger | None = None,
) -> CleanupSummary:
    """Verifica itens enviados no registro, reconfirma no Google Drive e limpa locais se executar=True."""
    log = logger or logging.getLogger("reencoding_animes.limpeza")
    summary = CleanupSummary()

    registry = UploadRegistry(registry_path)
    summary.sincronizados_de_enviados = registry.sincronizar_pasta_enviados(pasta_enviados)
    if summary.sincronizados_de_enviados > 0:
        log.debug(
            "Sincronizado(s) %d item(ns) de '%s' para o registro '%s'.",
            summary.sincronizados_de_enviados,
            pasta_enviados,
            registry_path,
        )

    filtros = {f.removesuffix(".tar.gpg").lower() for f in apenas} if apenas else None

    pendentes_raw: list[dict[str, Any]] = []
    for arquivo_tar in sorted(registry.itens.keys(), key=str.lower):
        entry = registry.itens[arquivo_tar]
        nome_sem_ext = arquivo_tar.removesuffix(".tar.gpg").lower()
        if filtros is not None and nome_sem_ext not in filtros:
            continue
        if entry.get("status") == "limpo":
            summary.ja_limpos_anteriormente += 1
            continue
        pendentes_raw.append(entry)

    if not pendentes_raw:
        log.info(
            "Nada para limpar (%d item(ns) já limpo(s) no registro).",
            summary.ja_limpos_anteriormente,
        )
        return summary

    modo_txt = "EXECUÇÃO" if executar else "SIMULAÇÃO"
    log.info(
        "Limpeza Local (%s) — %d pendente(s) | %d já limpo(s)\n",
        modo_txt,
        len(pendentes_raw),
        summary.ja_limpos_anteriormente,
    )

    if verificar_drive and client is None:
        raise RuntimeError(
            "Cliente Google Drive obrigatório quando a verificação no Drive está ativa "
            "(ou passe --sem-verificar-drive)."
        )

    candidatos_aprovados: list[CleanupCandidate] = []
    total = len(pendentes_raw)

    for idx, entry in enumerate(pendentes_raw, start=1):
        prefixo = f"[{idx}/{total}]"
        arquivo_tar = str(entry["arquivo_tar"])
        nome_pasta = str(entry.get("nome_pasta") or arquivo_tar.removesuffix(".tar.gpg"))
        drive_file_id = str(entry.get("drive_file_id") or "")
        pasta_remota = str(entry.get("pasta_remota") or "Animes/original")
        md5_tar = str(entry.get("md5_tar") or "")
        tamanho_tar_esperado = int(entry.get("tamanho_tar_bytes") or 0)

        if verificar_drive:
            if not drive_file_id:
                msg = f"Registro sem drive_file_id para '{arquivo_tar}'; limpeza bloqueada por segurança."
                log.error("%s BLOQUEADO: %s", prefixo, msg)
                summary.resultados.append(
                    CleanupItemResult(
                        arquivo_tar=arquivo_tar,
                        status=CleanupItemStatus.BLOQUEADO_DRIVE,
                        mensagem=msg,
                    )
                )
                continue

            ok_drive, motivo_drive = client.verify_file_intact(
                drive_file_id,
                expected_size=tamanho_tar_esperado or None,
                expected_md5=md5_tar or None,
            )
            if not ok_drive:
                log.error("%s BLOQUEADO (Google Drive): '%s' — %s", prefixo, arquivo_tar, motivo_drive)
                summary.resultados.append(
                    CleanupItemResult(
                        arquivo_tar=arquivo_tar,
                        status=CleanupItemStatus.BLOQUEADO_DRIVE,
                        mensagem=motivo_drive,
                    )
                )
                continue
            log.debug("%s Drive OK: '%s' (id=%s | %s)", prefixo, arquivo_tar, drive_file_id, pasta_remota)

        tar_local = Path(entry["caminho_tar_local"]) if entry.get("caminho_tar_local") else (pasta_enviados / arquivo_tar)
        tar_existe = tar_local.is_file()
        tar_bytes = tar_local.stat().st_size if tar_existe else 0

        origem_path = Path(entry["caminho_origem"]) if entry.get("caminho_origem") else None
        origem_existe = False
        origem_bytes = 0
        if origem_path is not None and origem_path.exists():
            seguro, motivo_seg = _validar_origem_segura_para_remocao(origem_path, repo_root=repo_root)
            if not seguro:
                log.error("%s ERRO DE SEGURANÇA em '%s': %s", prefixo, arquivo_tar, motivo_seg)
                summary.resultados.append(
                    CleanupItemResult(
                        arquivo_tar=arquivo_tar,
                        status=CleanupItemStatus.ERRO,
                        mensagem=motivo_seg,
                    )
                )
                continue
            origem_existe = True
            origem_bytes = _calcular_tamanho_origem(origem_path)

        meta_local = (
            Path(entry["caminho_meta_local"])
            if entry.get("caminho_meta_local")
            else (pasta_enviados / f"{arquivo_tar.removesuffix('.tar.gpg')}.meta.json")
        )
        if not meta_local.is_file():
            meta_local = None

        candidato = CleanupCandidate(
            arquivo_tar=arquivo_tar,
            nome_pasta=nome_pasta,
            drive_file_id=drive_file_id,
            pasta_remota=pasta_remota,
            md5_tar=md5_tar,
            tamanho_tar_esperado=tamanho_tar_esperado,
            caminho_tar_local=tar_local,
            tar_existe=tar_existe,
            tar_bytes_local=tar_bytes,
            caminho_origem=origem_path,
            origem_existe=origem_existe,
            origem_bytes_local=origem_bytes,
            caminho_meta_local=meta_local,
        )
        candidatos_aprovados.append(candidato)

        drive_tag = "OK" if verificar_drive else "não verificado"
        tar_txt = format_bytes(tar_bytes) if tar_existe else "ausente"
        orig_txt = format_bytes(origem_bytes) if origem_existe else "ausente"
        log.info("  %s %s", prefixo, nome_pasta)
        log.info(
            "        Drive: %s  |  .tar: %s  |  Original: %s  |  Liberar: %s\n",
            drive_tag,
            tar_txt,
            orig_txt,
            format_bytes(candidato.total_a_liberar_bytes),
        )
        log.debug("        .tar local    : %s", tar_local)
        log.debug("        pasta original: %s", origem_path)

    if not candidatos_aprovados:
        return summary

    if not executar:
        for c in candidatos_aprovados:
            summary.resultados.append(
                CleanupItemResult(
                    arquivo_tar=c.arquivo_tar,
                    status=CleanupItemStatus.SIMULADO,
                    espaco_liberado_bytes=c.total_a_liberar_bytes,
                    mensagem="Simulação: seria limpo com --executar.",
                )
            )
        return summary

    if confirmar_fn is not None and not confirmar_fn(candidatos_aprovados):
        log.warning("Limpeza cancelada pelo usuário. Nenhum arquivo foi apagado.")
        for c in candidatos_aprovados:
            summary.resultados.append(
                CleanupItemResult(
                    arquivo_tar=c.arquivo_tar,
                    status=CleanupItemStatus.CANCELADO,
                    mensagem="Cancelado pelo usuário.",
                )
            )
        return summary

    # Execução efetiva da limpeza item a item, atualizando o registro imediatamente após cada sucesso.
    for idx, c in enumerate(candidatos_aprovados, start=1):
        prefixo = f"[{idx}/{len(candidatos_aprovados)}]"
        try:
            tar_removido = False
            origem_removida = False
            liberado = 0

            if c.tar_existe and c.caminho_tar_local is not None and c.caminho_tar_local.is_file():
                c.caminho_tar_local.unlink()
                tar_removido = True
                liberado += c.tar_bytes_local

            if c.origem_existe and c.caminho_origem is not None and c.caminho_origem.exists():
                if c.caminho_origem.is_dir():
                    shutil.rmtree(c.caminho_origem)
                else:
                    c.caminho_origem.unlink()
                origem_removida = True
                liberado += c.origem_bytes_local

            meta_arquivado = _arquivar_meta(c.caminho_meta_local, pasta_metas_arquivo)

            registry.registrar_limpeza(
                c.arquivo_tar,
                tar_removido=tar_removido,
                origem_removida=origem_removida,
                espaco_liberado_bytes=liberado,
                caminho_meta_arquivado=meta_arquivado,
            )

            log.info(
                "  %s LIMPO: %s (-%s)",
                prefixo,
                c.nome_pasta,
                format_bytes(liberado),
            )
            summary.resultados.append(
                CleanupItemResult(
                    arquivo_tar=c.arquivo_tar,
                    status=CleanupItemStatus.LIMPO,
                    espaco_liberado_bytes=liberado,
                    tar_removido=tar_removido,
                    origem_removida=origem_removida,
                    mensagem="Limpeza concluída e registrada.",
                )
            )
        except Exception as exc:
            msg = f"Falha ao limpar '{c.arquivo_tar}': {exc}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(
                CleanupItemResult(
                    arquivo_tar=c.arquivo_tar,
                    status=CleanupItemStatus.ERRO,
                    mensagem=msg,
                )
            )

    return summary
