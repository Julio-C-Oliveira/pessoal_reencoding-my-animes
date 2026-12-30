"""Auditoria de parâmetros de reencode comparando arquivos processados com a configuração atual."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from encoder import EncodeConfig

MOTOR_BUSCA_NATIVO = "nativo_vmaf_harmonico_pior_amostra"
DEFAULT_VMAF_MODEL_LABEL = "auto (vmaf_v0.6.1 / vmaf_4k_v0.6.1)"

DIRECOES_VALIDAS = (
    "todos",
    "mais_flexivel",
    "mais_rigoroso",
    "misto",
    "alterado",
    "legado_sem_parametros",
)

PARAMETROS_AUDITAVEIS: tuple[str, ...] = (
    "motor_busca_crf",
    "encoder_video",
    "pix_fmt",
    "preset",
    "min_vmaf",
    "min_vmaf_p5",
    "min_crf",
    "max_crf",
    "svt_params",
    "sample_percent",
    "sample_duration_sec",
    "min_samples",
    "max_samples",
    "vmaf_model",
    "max_encoded_percent",
    "audio_bitrate_stereo_kbps",
    "audio_bitrate_surround_kbps",
    "min_tar_saving_percent",
)

_PARAMETROS_NUMERICOS = frozenset(
    {
        "preset",
        "min_vmaf",
        "min_vmaf_p5",
        "min_crf",
        "max_crf",
        "sample_percent",
        "sample_duration_sec",
        "min_samples",
        "max_samples",
        "max_encoded_percent",
        "audio_bitrate_stereo_kbps",
        "audio_bitrate_surround_kbps",
        "min_tar_saving_percent",
    }
)

# Parâmetros introduzidos junto com o motor nativo (ausentes em registros legados do ab-av1).
_PARAMETROS_EXCLUSIVOS_NATIVO = frozenset(
    {
        "min_vmaf_p5",
        "min_crf",
        "max_crf",
        "svt_params",
        "sample_percent",
        "sample_duration_sec",
        "min_samples",
        "max_samples",
        "vmaf_model",
    }
)


def serializar_parametros_config(config: EncodeConfig) -> dict[str, Any]:
    """Serializa a EncodeConfig no formato padrão gravado em .meta.json, .nao_compensou.json e checkpoints."""
    return {
        "motor_busca_crf": MOTOR_BUSCA_NATIVO,
        "encoder_video": "libsvtav1",
        "pix_fmt": config.pix_fmt,
        "preset": config.preset,
        "min_vmaf": config.min_vmaf,
        "min_vmaf_p5": config.min_vmaf_p5,
        "min_crf": config.min_crf,
        "max_crf": config.max_crf,
        "svt_params": config.svt_params,
        "sample_percent": config.sample_percent,
        "sample_duration_sec": config.sample_duration_sec,
        "min_samples": config.min_samples,
        "max_samples": config.max_samples,
        "vmaf_model": config.vmaf_model or DEFAULT_VMAF_MODEL_LABEL,
        "max_encoded_percent": config.max_encoded_percent,
        "audio_bitrate_stereo_kbps": config.audio_bitrate_stereo_kbps,
        "audio_bitrate_surround_kbps": config.audio_bitrate_surround_kbps,
        "min_tar_saving_percent": config.min_tar_saving_percent,
    }


@dataclass(frozen=True)
class ParamDiff:
    parametro: str
    anterior: Any
    atual: Any
    ausente_no_registro: bool = False


@dataclass
class AuditEntry:
    nome_base: str
    origem_registro: str  # "reencodado" | "nao_compensou" | "checkpoint"
    arquivo_registro: Path
    original_disponivel: bool
    sem_parametros_registrados: bool = False
    divergencias: list[ParamDiff] = field(default_factory=list)
    direcao: str = "compativel"  # compativel | mais_flexivel | mais_rigoroso | misto | alterado | legado_sem_parametros
    sugestao: str = ""
    resumo_diferencas: str = ""
    ganho_atual_percent: float | None = None
    episodios_mantidos_sem_av1: int | None = None
    total_episodios: int | None = None
    checkpoint_total_episodios: int = 0
    checkpoint_divergentes_episodios: int = 0
    checkpoint_sem_parametros_episodios: int = 0

    @property
    def compativel(self) -> bool:
        return (
            not self.sem_parametros_registrados
            and len(self.divergencias) == 0
            and self.checkpoint_divergentes_episodios == 0
        )


@dataclass
class ParamAuditSummary:
    parametros_atuais: dict[str, Any]
    itens: list[AuditEntry] = field(default_factory=list)

    @property
    def divergentes(self) -> list[AuditEntry]:
        return [item for item in self.itens if not item.compativel]

    @property
    def compativeis(self) -> list[AuditEntry]:
        return [item for item in self.itens if item.compativel]

    def filtrar_divergentes(self, direcao: str = "todos") -> list[AuditEntry]:
        if direcao == "todos":
            return self.divergentes
        return [item for item in self.divergentes if item.direcao == direcao]

    def nomes_reprocessaveis(self, direcao: str = "todos") -> list[str]:
        """Retorna lista deduplicada de nome_base divergentes com .tar.gpg presente em dir_entrada."""
        vistos: set[str] = set()
        nomes: list[str] = []
        for item in self.filtrar_divergentes(direcao):
            if not item.original_disponivel:
                continue
            chave = item.nome_base.lower()
            if chave not in vistos:
                vistos.add(chave)
                nomes.append(item.nome_base)
        return nomes


def _normalizar_valor(parametro: str, valor: Any) -> Any:
    if parametro == "svt_params":
        if valor is None:
            return None
        txt = str(valor).strip()
        return txt if txt else None
    if parametro == "vmaf_model":
        if valor is None:
            return DEFAULT_VMAF_MODEL_LABEL
        txt = str(valor).strip()
        return txt if txt else DEFAULT_VMAF_MODEL_LABEL
    if parametro in _PARAMETROS_NUMERICOS and valor is not None:
        try:
            return float(valor)
        except (TypeError, ValueError):
            return valor
    return valor


def _valores_iguais(parametro: str, a: Any, b: Any) -> bool:
    na = _normalizar_valor(parametro, a)
    nb = _normalizar_valor(parametro, b)
    if isinstance(na, float) and isinstance(nb, float):
        return abs(na - nb) < 1e-6
    return na == nb


def _formatar_valor(valor: Any, *, ausente: bool = False, parametro: str = "") -> str:
    if ausente:
        if parametro == "motor_busca_crf":
            return "ab-av1 (legado)"
        if parametro == "min_vmaf_p5":
            return "ausente (0)"
        return "ausente"
    if valor is None:
        return "padrão"
    if isinstance(valor, float):
        return f"{valor:g}"
    return str(valor)


def comparar_parametros(
    registrados: dict[str, Any],
    atuais: dict[str, Any],
) -> list[ParamDiff]:
    """Compara um dicionário de parâmetros salvos contra os parâmetros atuais normalizados."""
    diffs: list[ParamDiff] = []
    eh_nativo_registrado = registrados.get("motor_busca_crf") == MOTOR_BUSCA_NATIVO

    for chave in PARAMETROS_AUDITAVEIS:
        valor_atual = atuais.get(chave)
        presente = chave in registrados
        valor_reg = registrados.get(chave)

        # Compatibilidade retroativa: antes da flag --min-vmaf-p5, o motor nativo equivalia a P5=0 (desativado).
        if not presente and chave == "min_vmaf_p5" and eh_nativo_registrado:
            if _valores_iguais(chave, 0.0, valor_atual):
                continue
            diffs.append(
                ParamDiff(
                    parametro=chave,
                    anterior=None,
                    atual=valor_atual,
                    ausente_no_registro=True,
                )
            )
            continue

        if not presente:
            diffs.append(
                ParamDiff(
                    parametro=chave,
                    anterior=None,
                    atual=valor_atual,
                    ausente_no_registro=True,
                )
            )
            continue

        if not _valores_iguais(chave, valor_reg, valor_atual):
            diffs.append(
                ParamDiff(
                    parametro=chave,
                    anterior=valor_reg,
                    atual=valor_atual,
                    ausente_no_registro=False,
                )
            )

    return diffs


def _classificar_diff_individual(diff: ParamDiff) -> str:
    """Classifica um ParamDiff em 'mais_flexivel', 'mais_rigoroso' ou 'alterado'."""
    p = diff.parametro
    if p == "motor_busca_crf":
        if diff.ausente_no_registro and diff.atual == MOTOR_BUSCA_NATIVO:
            return "mais_rigoroso"
        return "alterado"

    # Parâmetros em que valor MAIOR exige mais qualidade / mais ganho -> mais rigoroso.
    if p in ("min_vmaf", "min_vmaf_p5", "min_tar_saving_percent"):
        ant = 0.0 if (diff.ausente_no_registro and p == "min_vmaf_p5") else diff.anterior
        if ant is None or diff.atual is None:
            return "alterado"
        try:
            a_f, b_f = float(ant), float(diff.atual)
        except (TypeError, ValueError):
            return "alterado"
        if b_f < a_f - 1e-6:
            return "mais_flexivel"
        if b_f > a_f + 1e-6:
            return "mais_rigoroso"
        return "alterado"

    # Parâmetros em que valor MAIOR permite mais compressão / menos descarte -> mais flexível.
    if p in ("max_crf", "max_encoded_percent"):
        if diff.anterior is None or diff.atual is None:
            return "alterado"
        try:
            a_f, b_f = float(diff.anterior), float(diff.atual)
        except (TypeError, ValueError):
            return "alterado"
        if b_f > a_f + 1e-6:
            return "mais_flexivel"
        if b_f < a_f - 1e-6:
            return "mais_rigoroso"
        return "alterado"

    return "alterado"


def classificar_direcao_diffs(diffs: list[ParamDiff]) -> str:
    """Classifica um conjunto de divergências em uma direção resumida."""
    if not diffs:
        return "compativel"

    # Se o motor mudou de ab-av1 (legado) para nativo, ignora os parâmetros exclusivos ausentes ao decidir a direção.
    mudou_de_legado_ab_av1 = any(
        d.parametro == "motor_busca_crf" and d.ausente_no_registro for d in diffs
    )
    diffs_relevantes = [
        d
        for d in diffs
        if not (mudou_de_legado_ab_av1 and d.ausente_no_registro and d.parametro in _PARAMETROS_EXCLUSIVOS_NATIVO)
    ]

    classes = {_classificar_diff_individual(d) for d in diffs_relevantes}
    if "mais_flexivel" in classes and "mais_rigoroso" in classes:
        return "misto"
    if "mais_flexivel" in classes:
        return "mais_flexivel"
    if "mais_rigoroso" in classes:
        return "mais_rigoroso"
    return "alterado"


def formatar_resumo_diffs(diffs: list[ParamDiff]) -> str:
    """Formata lista de ParamDiff de maneira concisa e legível."""
    if not diffs:
        return "nenhuma"

    mudou_de_legado_ab_av1 = any(
        d.parametro == "motor_busca_crf" and d.ausente_no_registro for d in diffs
    )
    partes: list[str] = []
    ocultos_legado = 0
    for d in diffs:
        if mudou_de_legado_ab_av1 and d.ausente_no_registro and d.parametro in _PARAMETROS_EXCLUSIVOS_NATIVO:
            ocultos_legado += 1
            continue
        ant_txt = _formatar_valor(d.anterior, ausente=d.ausente_no_registro, parametro=d.parametro)
        atu_txt = _formatar_valor(d.atual, parametro=d.parametro)
        partes.append(f"{d.parametro}: {ant_txt} -> {atu_txt}")

    if ocultos_legado > 0:
        partes.append(f"+{ocultos_legado} parâmetro(s) do motor nativo ausentes")

    return "; ".join(partes)


def _montar_sugestao(
    *,
    origem_registro: str,
    direcao: str,
    resumo_diffs: str,
    sem_parametros: bool,
    episodios_mantidos_sem_av1: int | None,
    total_episodios: int | None,
    checkpoint_div: int = 0,
    checkpoint_total: int = 0,
) -> str:
    if direcao == "compativel":
        return "Compatível com a configuração atual; nada a refazer."

    if origem_registro == "checkpoint":
        return (
            f"Checkpoint em andamento tem {checkpoint_div}/{checkpoint_total} episódio(s) analisados "
            f"sob outros parâmetros ({resumo_diffs}) — recomendado refazer com --force para não misturar critérios no .tar."
        )

    if sem_parametros:
        if origem_registro == "nao_compensou":
            return (
                "Registro 'nao_compensou' sem bloco de parâmetros (versão anterior) — "
                "recomendado reavaliar com os parâmetros atuais e reencodar se compensar."
            )
        return (
            "Registro sem bloco de parâmetros (versão anterior) — "
            "recomendado refazer a análise com os parâmetros atuais."
        )

    if direcao == "mais_flexivel":
        if origem_registro == "nao_compensou":
            return (
                f"Critério atual mais flexível ({resumo_diffs}) — anteriormente não compensou; "
                f"recomendado refazer a análise e reencodar se compensar."
            )
        if episodios_mantidos_sem_av1 and total_episodios:
            return (
                f"Critério atual mais flexível ({resumo_diffs}) e há "
                f"{episodios_mantidos_sem_av1}/{total_episodios} episódio(s) mantidos sem AV1 — "
                f"recomendado refazer a análise e reencodar se compensar."
            )
        return (
            f"Critério atual mais flexível ({resumo_diffs}) — pode permitir maior compressão; "
            f"recomendado refazer a análise e reencodar se compensar."
        )

    if direcao == "mais_rigoroso":
        if origem_registro == "nao_compensou":
            return (
                f"Critério atual mais rigoroso ({resumo_diffs}) — anteriormente já não compensou; "
                f"só vale reavaliar se também houve melhoria no motor de busca."
            )
        return (
            f"Critério atual mais rigoroso ({resumo_diffs}) — "
            f"recomendado refazer a análise a partir do original caso queira garantir o novo piso de qualidade."
        )

    if direcao == "misto":
        return (
            f"Parâmetros alterados em direções opostas ({resumo_diffs}) — "
            f"recomendado refazer a análise e reencodar se compensar."
        )

    return (
        f"Parâmetros diferentes da configuração atual ({resumo_diffs}) — "
        f"recomendado refazer a análise e reencodar se compensar."
    )


def _extrair_contagem_episodios(container: dict[str, Any]) -> tuple[int | None, int | None]:
    res_ep = container.get("resumo_episodios")
    if isinstance(res_ep, dict):
        total = res_ep.get("total")
        mantidos = res_ep.get("video_copiado_ou_mantido")
        return (
            int(total) if isinstance(total, int) else None,
            int(mantidos) if isinstance(mantidos, int) else None,
        )
    return None, None


def auditar_parametros_reencode(
    *,
    dir_entrada: Path | None,
    dir_saida: Path,
    dir_checkpoint: Path | None,
    config: EncodeConfig,
    apenas: list[str] | None = None,
    logger: logging.Logger | None = None,
) -> ParamAuditSummary:
    """Audita .meta.json, .nao_compensou.json e checkpoints comparando com a EncodeConfig atual."""
    log = logger or logging.getLogger("reencoding_animes.param_audit")
    parametros_atuais = serializar_parametros_config(config)
    summary = ParamAuditSummary(parametros_atuais=parametros_atuais)

    filtros: set[str] | None = None
    if apenas:
        filtros = {
            f.strip().removesuffix(".tar.gpg").removesuffix(".tar").lower()
            for f in apenas
            if f.strip()
        }

    def _aceito_pelo_filtro(nome_base: str) -> bool:
        if not filtros:
            return True
        return nome_base.lower() in filtros

    originais_disponiveis: set[str] = set()
    if dir_entrada is not None and dir_entrada.is_dir():
        for tar_path in dir_entrada.iterdir():
            if tar_path.is_file() and tar_path.name.endswith(".tar.gpg"):
                originais_disponiveis.add(tar_path.name[: -len(".tar.gpg")].lower())

    def _tem_original(nome_base: str) -> bool:
        return nome_base.lower() in originais_disponiveis

    # 1) Arquivos finalizados reencodados (*.meta.json)
    if dir_saida.is_dir():
        for meta_path in sorted(dir_saida.glob("*.meta.json"), key=lambda p: p.name.lower()):
            nome_base = meta_path.name[: -len(".meta.json")]
            if not _aceito_pelo_filtro(nome_base):
                continue
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("Ignorando '%s' na auditoria (JSON inválido): %s", meta_path.name, exc)
                continue
            rel = data.get("relatorio_reencode")
            if not isinstance(rel, dict):
                continue

            params_reg = rel.get("parametros")
            total_eps, mantidos = _extrair_contagem_episodios(rel)
            ganho_pct = rel.get("ganho_tar_percent")
            ganho_val = float(ganho_pct) if isinstance(ganho_pct, (int, float)) else None

            if not isinstance(params_reg, dict) or not params_reg:
                entry = AuditEntry(
                    nome_base=nome_base,
                    origem_registro="reencodado",
                    arquivo_registro=meta_path,
                    original_disponivel=_tem_original(nome_base),
                    sem_parametros_registrados=True,
                    direcao="legado_sem_parametros",
                    resumo_diferencas="bloco 'parametros' ausente",
                    ganho_atual_percent=ganho_val,
                    episodios_mantidos_sem_av1=mantidos,
                    total_episodios=total_eps,
                )
                entry.sugestao = _montar_sugestao(
                    origem_registro="reencodado",
                    direcao=entry.direcao,
                    resumo_diffs=entry.resumo_diferencas,
                    sem_parametros=True,
                    episodios_mantidos_sem_av1=mantidos,
                    total_episodios=total_eps,
                )
                summary.itens.append(entry)
                continue

            diffs = comparar_parametros(params_reg, parametros_atuais)
            direcao = classificar_direcao_diffs(diffs)
            resumo_diffs = formatar_resumo_diffs(diffs)
            entry = AuditEntry(
                nome_base=nome_base,
                origem_registro="reencodado",
                arquivo_registro=meta_path,
                original_disponivel=_tem_original(nome_base),
                sem_parametros_registrados=False,
                divergencias=diffs,
                direcao=direcao,
                resumo_diferencas=resumo_diffs,
                ganho_atual_percent=ganho_val,
                episodios_mantidos_sem_av1=mantidos,
                total_episodios=total_eps,
            )
            entry.sugestao = _montar_sugestao(
                origem_registro="reencodado",
                direcao=direcao,
                resumo_diffs=resumo_diffs,
                sem_parametros=False,
                episodios_mantidos_sem_av1=mantidos,
                total_episodios=total_eps,
            )
            summary.itens.append(entry)

        # 2) Arquivos avaliados como não compensando (*.nao_compensou.json)
        for nc_path in sorted(dir_saida.glob("*.nao_compensou.json"), key=lambda p: p.name.lower()):
            nome_base = nc_path.name[: -len(".nao_compensou.json")]
            if not _aceito_pelo_filtro(nome_base):
                continue
            try:
                data = json.loads(nc_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("Ignorando '%s' na auditoria (JSON inválido): %s", nc_path.name, exc)
                continue
            if not isinstance(data, dict):
                continue

            params_reg = data.get("parametros")
            total_eps, mantidos = _extrair_contagem_episodios(data)

            if not isinstance(params_reg, dict) or not params_reg:
                entry = AuditEntry(
                    nome_base=nome_base,
                    origem_registro="nao_compensou",
                    arquivo_registro=nc_path,
                    original_disponivel=_tem_original(nome_base),
                    sem_parametros_registrados=True,
                    direcao="legado_sem_parametros",
                    resumo_diferencas="bloco 'parametros' ausente (versão anterior)",
                    episodios_mantidos_sem_av1=mantidos,
                    total_episodios=total_eps,
                )
                entry.sugestao = _montar_sugestao(
                    origem_registro="nao_compensou",
                    direcao=entry.direcao,
                    resumo_diffs=entry.resumo_diferencas,
                    sem_parametros=True,
                    episodios_mantidos_sem_av1=mantidos,
                    total_episodios=total_eps,
                )
                summary.itens.append(entry)
                continue

            diffs = comparar_parametros(params_reg, parametros_atuais)
            direcao = classificar_direcao_diffs(diffs)
            resumo_diffs = formatar_resumo_diffs(diffs)
            entry = AuditEntry(
                nome_base=nome_base,
                origem_registro="nao_compensou",
                arquivo_registro=nc_path,
                original_disponivel=_tem_original(nome_base),
                sem_parametros_registrados=False,
                divergencias=diffs,
                direcao=direcao,
                resumo_diferencas=resumo_diffs,
                episodios_mantidos_sem_av1=mantidos,
                total_episodios=total_eps,
            )
            entry.sugestao = _montar_sugestao(
                origem_registro="nao_compensou",
                direcao=direcao,
                resumo_diffs=resumo_diffs,
                sem_parametros=False,
                episodios_mantidos_sem_av1=mantidos,
                total_episodios=total_eps,
            )
            summary.itens.append(entry)

    # 3) Checkpoints em andamento (dir_checkpoint/<anime>/*.ep.json)
    if dir_checkpoint is not None and dir_checkpoint.is_dir():
        for ck_anime_dir in sorted(dir_checkpoint.iterdir(), key=lambda p: p.name.lower()):
            if not ck_anime_dir.is_dir():
                continue
            nome_base = ck_anime_dir.name
            if not _aceito_pelo_filtro(nome_base):
                continue

            ep_jsons = sorted(ck_anime_dir.glob("*.ep.json"), key=lambda p: p.name.lower())
            if not ep_jsons:
                continue

            total_ck = 0
            div_ck = 0
            sem_param_ck = 0
            diffs_unicos: dict[tuple[str, str, str, bool], ParamDiff] = {}

            for ep_path in ep_jsons:
                try:
                    payload = json.loads(ep_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                total_ck += 1
                params_ep = payload.get("parametros")
                if not isinstance(params_ep, dict) or not params_ep:
                    sem_param_ck += 1
                    div_ck += 1
                    continue
                ep_diffs = comparar_parametros(params_ep, parametros_atuais)
                if ep_diffs:
                    div_ck += 1
                    for d in ep_diffs:
                        key = (
                            d.parametro,
                            repr(_normalizar_valor(d.parametro, d.anterior)),
                            repr(_normalizar_valor(d.parametro, d.atual)),
                            d.ausente_no_registro,
                        )
                        diffs_unicos[key] = d

            if total_ck == 0:
                continue

            diffs_lista = list(diffs_unicos.values())
            partes_ck: list[str] = []
            if sem_param_ck > 0:
                partes_ck.append(f"{sem_param_ck} ep(s) sem parâmetros registrados")
            if diffs_lista:
                partes_ck.append(formatar_resumo_diffs(diffs_lista))
            resumo_ck = "; ".join(partes_ck) if partes_ck else "nenhuma"

            if div_ck == 0:
                direcao_ck = "compativel"
            elif sem_param_ck == div_ck:
                direcao_ck = "legado_sem_parametros"
            else:
                direcao_ck = classificar_direcao_diffs(diffs_lista)

            entry = AuditEntry(
                nome_base=nome_base,
                origem_registro="checkpoint",
                arquivo_registro=ck_anime_dir,
                original_disponivel=_tem_original(nome_base),
                sem_parametros_registrados=(sem_param_ck == total_ck),
                divergencias=diffs_lista,
                direcao=direcao_ck,
                resumo_diferencas=resumo_ck,
                checkpoint_total_episodios=total_ck,
                checkpoint_divergentes_episodios=div_ck,
                checkpoint_sem_parametros_episodios=sem_param_ck,
            )
            entry.sugestao = _montar_sugestao(
                origem_registro="checkpoint",
                direcao=direcao_ck,
                resumo_diffs=resumo_ck,
                sem_parametros=(sem_param_ck == total_ck),
                episodios_mantidos_sem_av1=None,
                total_episodios=None,
                checkpoint_div=div_ck,
                checkpoint_total=total_ck,
            )
            summary.itens.append(entry)

    summary.itens.sort(key=lambda item: (item.nome_base.lower(), item.origem_registro))
    return summary


def formatar_relatorio_auditoria(
    summary: ParamAuditSummary,
    *,
    direcao_filtro: str = "todos",
) -> str:
    """Formata um relatório textual legível para CLI e Colab com sugestões acionáveis."""
    divergentes_todos = summary.divergentes
    divergentes_filtrados = summary.filtrar_divergentes(direcao_filtro)
    reprocessaveis = summary.nomes_reprocessaveis(direcao_filtro)

    por_direcao: dict[str, int] = {}
    for item in divergentes_todos:
        por_direcao[item.direcao] = por_direcao.get(item.direcao, 0) + 1

    linhas = [
        "=" * 60,
        "AUDITORIA DE PARÂMETROS vs. CONFIGURAÇÃO ATUAL",
        "=" * 60,
        f"  Total analisados      : {len(summary.itens)}",
        f"  Compatíveis           : {len(summary.compativeis)}",
        f"  Divergentes (total)   : {len(divergentes_todos)}",
    ]
    if direcao_filtro != "todos":
        linhas.append(f"  Filtro aplicado       : {direcao_filtro} ({len(divergentes_filtrados)} item(ns))")
    linhas.append(f"  Reprocessáveis (.tar) : {len(reprocessaveis)}")

    labels_direcao = [
        ("mais_flexivel", "Critério atual mais flexível (pode comprimir mais)"),
        ("mais_rigoroso", "Critério atual mais rigoroso (pode melhorar qualidade)"),
        ("misto", "Mudanças em direções opostas"),
        ("alterado", "Outros parâmetros alterados"),
        ("legado_sem_parametros", "Sem parâmetros registrados (versão anterior)"),
    ]
    for chave_dir, desc_dir in labels_direcao:
        qtd = por_direcao.get(chave_dir, 0)
        if qtd > 0:
            linhas.append(f"    - {desc_dir}: {qtd}")

    if not divergentes_filtrados:
        linhas.extend(
            [
                "-" * 60,
                "Nenhum arquivo divergente encontrado para o filtro selecionado.",
                "=" * 60,
            ]
        )
        return "\n".join(linhas)

    linhas.extend(
        [
            "-" * 60,
            "ARQUIVOS COM PARÂMETROS DIVERGENTES (sugestões de reanálise):",
            "",
        ]
    )

    for idx, item in enumerate(divergentes_filtrados, start=1):
        detalhes_origem: list[str] = [item.origem_registro]
        if item.origem_registro == "reencodado" and item.ganho_atual_percent is not None:
            detalhes_origem.append(f"ganho atual: {item.ganho_atual_percent:.2f}%")
        if item.episodios_mantidos_sem_av1 is not None and item.total_episodios is not None:
            detalhes_origem.append(
                f"{item.episodios_mantidos_sem_av1}/{item.total_episodios} ep(s) sem AV1"
            )
        if item.origem_registro == "checkpoint":
            detalhes_origem.append(
                f"{item.checkpoint_divergentes_episodios}/{item.checkpoint_total_episodios} ep(s) divergentes"
            )

        orig_txt = (
            "disponível em dir_entrada (pronto para reprocessar)"
            if item.original_disponivel
            else "NÃO encontrado em dir_entrada (não pode ser reprocessado automaticamente)"
        )
        linhas.extend(
            [
                f"  [{idx}] {item.nome_base}  ({' | '.join(detalhes_origem)})",
                f"      Classificação : {item.direcao}",
                f"      Diferenças    : {item.resumo_diferencas}",
                f"      Sugestão      : {item.sugestao}",
                f"      Original      : {orig_txt}",
                "",
            ]
        )

    linhas.append("=" * 60)
    return "\n".join(linhas)
