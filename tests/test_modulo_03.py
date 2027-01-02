"""Testes automatizados do Módulo 03 (reencode AV1/Opus, checkpoint criptografado e relatórios)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_03_DIR = REPO_ROOT / "03_reencode_colab"
for entry in (str(REPO_ROOT), str(MOD_03_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from crf_search import (  # noqa: E402
    CrfSearchResult,
    SampleEvalResult,
    SampleReference,
    build_sample_encode_command,
    calcular_percentil,
    parse_libvmaf_json,
    planejar_amostras,
    run_native_crf_search,
    selecionar_modelo_vmaf,
)
from encoder import (  # noqa: E402
    EncodeConfig,
    build_ffmpeg_command,
    planejar_faixas_audio,
)
from media_probe import AudioStreamInfo, probe_media  # noqa: E402
from param_audit import (  # noqa: E402
    auditar_parametros_reencode,
    comparar_parametros,
    formatar_relatorio_auditoria,
    serializar_parametros_config,
)
from reencoder import (  # noqa: E402
    _identificar_pasta_raiz_extraida,
    _planejar_caminhos_saida,
    coletar_info_sistema,
    criptografar_arquivo_para_checkpoint,
    descriptografar_arquivo_de_checkpoint,
    descriptografar_e_extrair_tar,
    empacotar_e_criptografar_pasta,
    estimar_tempo_episodios_segundos,
    estimar_tempo_reencode_segundos,
)


def _load_module_03_main():
    main_path = MOD_03_DIR / "main.py"
    spec = importlib.util.spec_from_file_location("modulo_03_main", main_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULO_03 = _load_module_03_main()


def _gerar_video_teste_mkv(
    destino: Path,
    *,
    audio_codec: str = "pcm_s16le",
    audio_bitrate: str | None = None,
    duration_sec: int = 3,
    incluir_legenda: bool = True,
) -> None:
    """Gera um MKV sintético real com vídeo, áudio e legenda opcional via ffmpeg."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration_sec}:size=160x120:rate=15",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_sec}:sample_rate=48000",
    ]

    srt_path: Path | None = None
    if incluir_legenda:
        srt_path = destino.with_suffix(".tmp.srt")
        srt_path.write_text(
            "1\n00:00:00,100 --> 00:00:02,000\nLegenda de teste anime!\n",
            encoding="utf-8",
        )
        cmd.extend(["-i", str(srt_path)])

    cmd.extend(["-map", "0:v", "-map", "1:a"])
    if incluir_legenda:
        cmd.extend(["-map", "2:s"])

    cmd.extend(["-c:v", "mpeg4", "-q:v", "5", "-c:a", audio_codec])
    if audio_bitrate:
        cmd.extend(["-b:a", audio_bitrate])
    if incluir_legenda:
        cmd.extend(["-c:s", "srt"])

    cmd.append(str(destino))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Falha gerando vídeo sintético: {proc.stderr}")
    finally:
        if srt_path is not None:
            srt_path.unlink(missing_ok=True)


class TestModulo03Unit(unittest.TestCase):
    def test_planejar_amostras_proporcional_limites_e_sem_sobreposicao(self) -> None:
        # Vídeos curtos (<= 60s) são avaliados por inteiro em 1 única amostra.
        w_curto = planejar_amostras(45.0)
        self.assertEqual(len(w_curto), 1)
        self.assertIsNone(w_curto[0].duration_sec)

        w_60 = planejar_amostras(60.0)
        self.assertEqual(len(w_60), 1)
        self.assertIsNone(w_60[0].duration_sec)

        # Vídeo de 70s cai no mínimo de 4 amostras x 12s sem sobreposição.
        w_70 = planejar_amostras(70.0)
        self.assertEqual(len(w_70), 4)
        for a, b in zip(w_70, w_70[1:]):
            assert a.duration_sec is not None
            self.assertLessEqual(a.start_sec + a.duration_sec, b.start_sec)

        # Episódio típico de 24 min (1440s) -> exatamente 18 amostras x 12s = 216s (15%).
        w_24m = planejar_amostras(1440.0)
        self.assertEqual(len(w_24m), 18)
        self.assertAlmostEqual(sum(w.duration_sec or 0.0 for w in w_24m), 216.0)
        self.assertGreater(w_24m[0].start_sec, 0.0)
        assert w_24m[-1].duration_sec is not None
        self.assertLess(w_24m[-1].start_sec + w_24m[-1].duration_sec, 1440.0)
        for a, b in zip(w_24m, w_24m[1:]):
            assert a.duration_sec is not None
            self.assertLess(a.start_sec + a.duration_sec, b.start_sec)

        # Filme de 2h (7200s) -> limitado ao teto de 36 amostras.
        w_filme = planejar_amostras(7200.0)
        self.assertEqual(len(w_filme), 36)

    def test_selecionar_modelo_vmaf_percentil_e_parse_json(self) -> None:
        self.assertEqual(selecionar_modelo_vmaf(1080), "vmaf_v0.6.1")
        self.assertEqual(selecionar_modelo_vmaf(1440), "vmaf_v0.6.1")
        self.assertEqual(selecionar_modelo_vmaf(2160), "vmaf_4k_v0.6.1")
        self.assertEqual(selecionar_modelo_vmaf(1080, "vmaf_v0.6.1neg"), "vmaf_v0.6.1neg")

        self.assertAlmostEqual(calcular_percentil([90.0, 92.0, 95.0, 98.0, 100.0], 5.0), 90.4)
        self.assertAlmostEqual(calcular_percentil([96.5], 5.0), 96.5)

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "vmaf.json"
            jpath.write_text(
                json.dumps(
                    {
                        "frames": [
                            {"frameNum": 0, "metrics": {"vmaf": 92.0}},
                            {"frameNum": 1, "metrics": {"vmaf": 97.0}},
                            {"frameNum": 2, "metrics": {"vmaf": 98.0}},
                        ],
                        "pooled_metrics": {
                            "vmaf": {
                                "min": 92.0,
                                "mean": 95.6667,
                                "harmonic_mean": 95.59,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            hm, mean_v, min_v, frames = parse_libvmaf_json(jpath)
            self.assertAlmostEqual(hm, 95.59)
            self.assertAlmostEqual(mean_v, 95.6667)
            self.assertAlmostEqual(min_v, 92.0)
            self.assertEqual(frames, [92.0, 97.0, 98.0])

    def test_busca_binaria_nativa_short_circuit_e_ordenacao_adaptativa(self) -> None:
        # 6 amostras: amostra #4 (idx 4) é a cena de ação difícil; só atinge >= 95.0 em CRF <= 20.
        cfg = EncodeConfig(
            min_crf=14,
            max_crf=35,
            min_vmaf=95.0,
            max_encoded_percent=95.0,
            sample_percent=15.0,
            sample_duration_sec=12.0,
            min_samples=6,
            max_samples=6,
        )
        chamadas_por_crf: dict[int, list[int]] = {}

        def fake_extractor(_input, windows, ref_dir, _info, **_kw):
            return [
                SampleReference(
                    index=w.index,
                    start_sec=w.start_sec,
                    duration_sec=w.duration_sec,
                    path=ref_dir / f"ref_{w.index:02d}.mkv",
                    ref_bytes=100_000,
                )
                for w in windows
            ]

        def fake_evaluator(ref: SampleReference, crf: int, _cfg, _iter_dir, **_kw) -> SampleEvalResult:
            chamadas_por_crf.setdefault(crf, []).append(ref.index)
            if ref.index == 4:
                hm = 102.0 - 0.35 * crf  # CRF 20 -> 95.0; CRF 21 -> 94.65 (< 95)
            else:
                hm = 105.0 - 0.30 * crf  # Cenas fáceis sempre altas
            enc_bytes = int(100_000 * max(0.2, 1.05 - 0.02 * crf))  # CRF 20 -> 65%
            return SampleEvalResult(
                index=ref.index,
                ref_bytes=ref.ref_bytes,
                enc_bytes=enc_bytes,
                harmonic_mean=hm,
                mean=hm + 0.5,
                min_score=hm - 1.0,
                frame_scores=[hm - 0.5, hm, hm + 0.5],
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dummy_vid = root / "ep.mkv"
            dummy_vid.write_bytes(b"x" * 1000)
            from media_probe import MediaInfo, VideoStreamInfo

            fake_info = MediaInfo(
                path=dummy_vid,
                file_size_bytes=1_000_000,
                format_name="matroska",
                duration_sec=600.0,
                video_streams=[VideoStreamInfo(0, "h264", 1920, 1080, "yuv420p", 8, 5_000_000, 600.0)],
                audio_streams=[],
                subtitle_count=0,
                attachment_count=0,
            )

            res = run_native_crf_search(
                dummy_vid,
                cfg,
                root / "tmp",
                orig_info=fake_info,
                sample_extractor=fake_extractor,
                sample_evaluator=fake_evaluator,
            )

        self.assertTrue(res.sucesso)
        self.assertEqual(res.crf, 20)
        self.assertAlmostEqual(res.vmaf_pior_amostra_harmonico or 0.0, 95.0, places=2)
        self.assertEqual(res.vmaf, res.vmaf_pior_amostra_harmonico)
        self.assertGreater(res.vmaf_medio or 0.0, 95.0)
        self.assertIsNotNone(res.vmaf_p5)
        self.assertEqual(res.amostras_avaliadas, 6)
        self.assertAlmostEqual(res.predicted_percent or 0.0, 65.0, places=1)

        # Primeira tentativa (CRF 24) deve abortar na amostra #4 (não avalia #5) -> short-circuit!
        self.assertEqual(chamadas_por_crf[24], [0, 1, 2, 3, 4])
        # Próxima tentativa (CRF 18) deve testar a amostra #4 PRIMEIRO (ordenação adaptativa)!
        self.assertEqual(chamadas_por_crf[18][0], 4)
        # Tentativa seguinte que falha (CRF 21) deve falhar logo na 1ª amostra (#4) -> 1 amostra só!
        self.assertEqual(chamadas_por_crf[21], [4])

    def test_busca_binaria_trava_p5_por_amostra_short_circuit_e_desativacao(self) -> None:
        # Amostra #3 sempre passa no harmônico (>= 95.5), mas tem rajada de ação onde P5 cai < 93 acima de CRF 22!
        def fake_extractor(_input, windows, ref_dir, _info, **_kw):
            return [
                SampleReference(
                    index=w.index,
                    start_sec=w.start_sec,
                    duration_sec=w.duration_sec,
                    path=ref_dir / f"ref_{w.index:02d}.mkv",
                    ref_bytes=100_000,
                )
                for w in windows
            ]

        chamadas_por_crf: dict[int, list[int]] = {}

        def fake_evaluator(ref: SampleReference, crf: int, _cfg, _iter_dir, **_kw) -> SampleEvalResult:
            chamadas_por_crf.setdefault(crf, []).append(ref.index)
            hm = 97.5 - 0.05 * crf  # Mesmo em CRF 35 dá 95.75 (sempre >= 95!)
            if ref.index == 3:
                sample_p5 = 104.0 - 0.50 * crf  # CRF 22 -> 93.0; CRF 23 -> 92.5 (< 93)
            else:
                sample_p5 = 97.0 - 0.05 * crf
            enc_bytes = int(100_000 * max(0.25, 1.0 - 0.015 * crf))
            return SampleEvalResult(
                index=ref.index,
                ref_bytes=ref.ref_bytes,
                enc_bytes=enc_bytes,
                harmonic_mean=hm,
                mean=hm + 0.3,
                min_score=sample_p5 - 1.0,
                frame_scores=[sample_p5, hm, hm + 0.5],
                p5=sample_p5,
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dummy_vid = root / "ep_p5.mkv"
            dummy_vid.write_bytes(b"x" * 1000)
            from media_probe import MediaInfo, VideoStreamInfo

            fake_info = MediaInfo(
                path=dummy_vid,
                file_size_bytes=1_000_000,
                format_name="matroska",
                duration_sec=600.0,
                video_streams=[VideoStreamInfo(0, "h264", 1920, 1080, "yuv420p", 8, 5_000_000, 600.0)],
                audio_streams=[],
                subtitle_count=0,
                attachment_count=0,
            )

            # Com min_vmaf_p5=93.0 -> deve travar em CRF 22 e abortar cedo na amostra #3
            cfg_com_p5 = EncodeConfig(
                min_crf=14,
                max_crf=35,
                min_vmaf=95.0,
                min_vmaf_p5=93.0,
                max_encoded_percent=95.0,
                min_samples=6,
                max_samples=6,
            )
            res_p5 = run_native_crf_search(
                dummy_vid,
                cfg_com_p5,
                root / "tmp1",
                orig_info=fake_info,
                sample_extractor=fake_extractor,
                sample_evaluator=fake_evaluator,
            )
            self.assertTrue(res_p5.sucesso)
            self.assertEqual(res_p5.crf, 22)
            self.assertAlmostEqual(res_p5.vmaf_pior_amostra_p5 or 0.0, 93.0, places=2)
            # CRF 24 falhou na amostra #3 (short-circuit: não avaliou #4 e #5)
            self.assertEqual(chamadas_por_crf[24], [0, 1, 2, 3])
            # Próxima iteração (CRF 18) priorizou a amostra #3 primeiro pela menor margem P5!
            self.assertEqual(chamadas_por_crf[18][0], 3)

            # Com min_vmaf_p5=0 (desativado) -> sobe até CRF 35 porque harmônico sempre passa!
            cfg_sem_p5 = EncodeConfig(
                min_crf=14,
                max_crf=35,
                min_vmaf=95.0,
                min_vmaf_p5=0.0,
                max_encoded_percent=95.0,
                min_samples=6,
                max_samples=6,
            )
            res_sem = run_native_crf_search(
                dummy_vid,
                cfg_sem_p5,
                root / "tmp2",
                orig_info=fake_info,
                sample_extractor=fake_extractor,
                sample_evaluator=fake_evaluator,
            )
            self.assertTrue(res_sem.sucesso)
            self.assertEqual(res_sem.crf, 35)

    def test_integracao_real_ffmpeg_libsvtav1_e_libvmaf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Usa nome real com colchetes, espaços e '+' para garantir compatibilidade com AVFilterGraph
            root = Path(tmp) / "[Aenianos] Amagi Brilliant Park + Especiais [BD][1080p][Completo]"
            root.mkdir(parents=True)
            vid = root / "[Aenianos]_Amagi_Brilliant_Park_01_[1920x1080].mkv"
            _gerar_video_teste_mkv(vid, audio_codec="pcm_s16le", duration_sec=2, incluir_legenda=False)
            cfg = EncodeConfig(
                preset=8,
                min_crf=18,
                max_crf=30,
                min_vmaf=88.0,
                min_vmaf_p5=85.0,
                max_encoded_percent=500.0,  # vídeo sintético muito curto; foco é validar pipeline real
                svt_params="tune=0",
            )
            res = run_native_crf_search(vid, cfg, root / "tmp")
            self.assertTrue(res.sucesso, msg=f"Motivo: {res.motivo_falha}")
            assert res.crf is not None
            self.assertGreaterEqual(res.crf, 18)
            self.assertLessEqual(res.crf, 30)
            self.assertGreaterEqual(res.vmaf_pior_amostra_harmonico or 0.0, 88.0)
            self.assertGreaterEqual(res.vmaf_pior_amostra_p5 or 0.0, 85.0)
            self.assertGreaterEqual(res.vmaf_medio or 0.0, 88.0)
            self.assertIsNotNone(res.vmaf_p5)
            self.assertEqual(res.amostras_avaliadas, 1)

    def test_planejamento_audio_stereo_surround_opus_e_aviso_lossy_baixo(self) -> None:
        streams = [
            AudioStreamInfo(1, 0, "flac", 2, "stereo", 48000, 900_000, "jpn", "Japonês"),
            AudioStreamInfo(2, 1, "dts", 6, "5.1", 48000, 1_536_000, "eng", "Inglês 5.1"),
            AudioStreamInfo(3, 2, "opus", 2, "stereo", 48000, 128_000, "por", "PT-BR Opus"),
            AudioStreamInfo(4, 3, "aac", 2, "stereo", 48000, 128_000, "spa", "AAC 128k"),
        ]
        cfg = EncodeConfig(audio_bitrate_stereo_kbps=160, audio_bitrate_surround_kbps=256)
        planos = planejar_faixas_audio(streams, cfg)

        self.assertEqual(planos[0].acao, "opus")
        self.assertEqual(planos[0].bitrate_alvo_kbps, 160)
        self.assertIsNone(planos[0].aviso)

        self.assertEqual(planos[1].acao, "opus")
        self.assertEqual(planos[1].bitrate_alvo_kbps, 256)

        self.assertEqual(planos[2].acao, "copy")
        self.assertIsNotNone(planos[2].aviso)

        self.assertEqual(planos[3].acao, "opus")
        self.assertIsNotNone(planos[3].aviso)
        assert planos[3].aviso is not None
        self.assertIn("abaixo do alvo Opus 160k", planos[3].aviso)

        cmd = build_ffmpeg_command(
            Path("in.mkv"),
            Path("out.mkv"),
            encode_video_av1=True,
            crf=28,
            config=cfg,
            audio_plans=planos,
        )
        self.assertIn("libsvtav1", cmd)
        self.assertIn("yuv420p10le", cmd)
        self.assertIn("-svtav1-params", cmd)
        self.assertIn("tune=0", cmd)
        self.assertIn("-mapping_family:a:1", cmd)
        self.assertIn("-c:a:2", cmd)
        self.assertIn("-c:s", cmd)
        self.assertIn("-c:t", cmd)

        sample_cmd = build_sample_encode_command(Path("ref.mkv"), Path("enc.mkv"), 28, cfg)
        self.assertIn("libsvtav1", sample_cmd)
        self.assertIn("yuv420p10le", sample_cmd)
        self.assertIn("-fps_mode", sample_cmd)
        self.assertIn("passthrough", sample_cmd)
        self.assertIn("-svtav1-params", sample_cmd)
        self.assertIn("tune=0", sample_cmd)

    def test_notebook_colab_eh_json_valido(self) -> None:
        nb_path = MOD_03_DIR / "colab_reencode.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertEqual(nb["nbformat"], 4)
        self.assertGreaterEqual(len(nb["cells"]), 8)
        all_source = "\n".join("".join(cell.get("source") or []) for cell in nb["cells"])
        self.assertNotIn("ab-av1", all_source)
        self.assertIn('SVT_PARAMS = "tune=0"', all_source)
        self.assertIn("MIN_VMAF_P5 = 92.0", all_source)
        self.assertIn("SAMPLE_PERCENT = 15.0", all_source)
        self.assertIn("[Aenianos] Amagi Brilliant Park + Especiais [BD][1080p][Completo].tar", all_source)
        self.assertIn("REPROCESSAR_DIVERGENTES = False", all_source)
        self.assertIn("--auditar-parametros", all_source)
        self.assertIn("--reprocessar-divergentes", all_source)
        self.assertIn("--auditar-direcao", all_source)
        self.assertIn('TIMEZONE = "America/Belem"', all_source)
        self.assertIn("--timezone", all_source)

    def test_configure_timezone_america_belem(self) -> None:
        from datetime import datetime, timedelta
        import time as _time
        from shared.logging_utils import configure_timezone

        tz_anterior = os.environ.get("TZ")
        try:
            aplicado = configure_timezone("America/Belem")
            self.assertEqual(aplicado, "America/Belem")
            offset = datetime.now().astimezone().utcoffset()
            self.assertEqual(offset, timedelta(hours=-3))
            self.assertIsNone(configure_timezone("Fuso/Inexistente"))
            self.assertIsNone(configure_timezone("local"))
        finally:
            if tz_anterior is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = tz_anterior
            if hasattr(_time, "tzset"):
                _time.tzset()

    def test_estimativa_tempo_e_info_sistema(self) -> None:
        info = coletar_info_sistema(Path("/tmp"), Path("/tmp"))
        self.assertGreaterEqual(info["cpu_count"], 1)
        self.assertIsNotNone(info["free_work_bytes"])

        # 12 episódios de 24 min em 1080p preset 4 com 2 vCPUs deve ser maior que com 8 vCPUs
        min_2cpu, max_2cpu = estimar_tempo_reencode_segundos(
            12 * 24 * 60, 12, altura_media=1080, preset=4, cpu_count=2
        )
        min_8cpu, max_8cpu = estimar_tempo_reencode_segundos(
            12 * 24 * 60, 12, altura_media=1080, preset=4, cpu_count=8
        )
        self.assertGreater(max_2cpu, min_2cpu)
        self.assertGreater(min_2cpu, min_8cpu)
        self.assertGreater(max_2cpu, max_8cpu)

    def test_colisao_extensao_mesma_subpasta(self) -> None:
        videos = [
            (Path("/a/Extras/clip.mkv"), Path("Extras/clip.mkv")),
            (Path("/a/Extras/clip.mp4"), Path("Extras/clip.mp4")),
            (Path("/a/Extras/clip.avi"), Path("Extras/clip.avi")),
            (Path("/a/S01/ep01.mp4"), Path("S01/ep01.mp4")),
            (Path("/a/S02/ep01.mp4"), Path("S02/ep01.mp4")),
        ]
        plano = _planejar_caminhos_saida(videos)
        self.assertEqual(plano[Path("Extras/clip.mkv")], Path("Extras/clip.mkv"))
        self.assertEqual(plano[Path("Extras/clip.mp4")], Path("Extras/clip__mp4.mkv"))
        self.assertEqual(plano[Path("Extras/clip.avi")], Path("Extras/clip__avi.mkv"))
        self.assertEqual(plano[Path("S01/ep01.mp4")], Path("S01/ep01.mkv"))
        self.assertEqual(plano[Path("S02/ep01.mp4")], Path("S02/ep01.mkv"))
        # Todos os caminhos de saída são distintos
        self.assertEqual(len({p.as_posix().lower() for p in plano.values()}), len(videos))

    def test_identificar_pasta_raiz_extraida_com_arquivo_unico_e_mesmo_nome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Caso 1: arquivo único com extensão (.mkv)
            ext1 = root / "ext1"
            ext1.mkdir()
            (ext1 / "Filme.mkv").write_bytes(b"conteudo-mkv")
            raiz1 = _identificar_pasta_raiz_extraida(ext1, fallback_name="Filme")
            self.assertEqual(raiz1, ext1 / "Filme")
            self.assertEqual((raiz1 / "Filme.mkv").read_bytes(), b"conteudo-mkv")

            # Caso 2: arquivo único sem extensão cujo nome coincide com fallback_name
            ext2 = root / "ext2"
            ext2.mkdir()
            (ext2 / "FilmeSemExt").write_bytes(b"conteudo-sem-ext")
            raiz2 = _identificar_pasta_raiz_extraida(ext2, fallback_name="FilmeSemExt")
            self.assertEqual(raiz2, ext2 / "FilmeSemExt")
            self.assertEqual((raiz2 / "FilmeSemExt").read_bytes(), b"conteudo-sem-ext")

    def test_eta_ponderado_resolucoes_e_duracoes_mistas(self) -> None:
        # 10 eps de 24 min em 720p + 2 OVAs de 50 min em 1080p
        misto = [(24 * 60.0, 720)] * 10 + [(50 * 60.0, 1080)] * 2
        tudo_1080p = [(24 * 60.0, 1080)] * 10 + [(50 * 60.0, 1080)] * 2

        min_misto, max_misto = estimar_tempo_episodios_segundos(misto, preset=4, cpu_count=4)
        min_1080, max_1080 = estimar_tempo_episodios_segundos(tudo_1080p, preset=4, cpu_count=4)

        self.assertGreater(max_misto, min_misto)
        self.assertLess(min_misto, min_1080)
        self.assertLess(max_misto, max_1080)

    def test_checkpoint_corrompido_na_remontagem_falha_e_limpa_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gnupg_home = root / ".gnupg"
            gnupg_home.mkdir(mode=0o700)
            with mock.patch.dict(os.environ, {"GNUPGHOME": str(gnupg_home)}, clear=False):
                orig = root / "ep01.mkv"
                orig.write_bytes(b"conteudo-video-valido-1234567890" * 100)
                ck_bin = root / "abc.bin.gpg"
                ck_meta = root / "abc.ep.json"
                ck_meta.write_text('{"report": {}}', encoding="utf-8")

                _sz, ck_sha = criptografar_arquivo_para_checkpoint(orig, ck_bin, "senha-teste")

                # Corrompe 1 byte mantendo exatamente o mesmo tamanho
                raw = bytearray(ck_bin.read_bytes())
                raw[-1] ^= 0xFF
                ck_bin.write_bytes(bytes(raw))

                destino = root / "saida" / "ep01.mkv"
                with self.assertRaises(RuntimeError) as ctx:
                    descriptografar_arquivo_de_checkpoint(
                        ck_bin,
                        destino,
                        "senha-teste",
                        expected_sha256=ck_sha,
                        meta_checkpoint_path=ck_meta,
                        remover_se_corrompido=True,
                    )
                self.assertIn("Checkpoint corrompido", str(ctx.exception))
                self.assertFalse(destino.exists())
                self.assertFalse(ck_bin.exists())
                self.assertFalse(ck_meta.exists())

    def test_auditoria_parametros_reencodados_nao_compensou_e_checkpoints(self) -> None:
        cfg_atual = EncodeConfig(min_vmaf=95.0, min_vmaf_p5=92.0)
        params_atuais = serializar_parametros_config(cfg_atual)

        # Normalização numérica: int 95 == float 95.0
        params_int = dict(params_atuais)
        params_int["min_vmaf"] = 95
        params_int["min_vmaf_p5"] = 92
        self.assertEqual(comparar_parametros(params_int, params_atuais), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_orig = root / "original"
            dir_out = root / "reencodados"
            dir_ck = root / ".checkpoint"
            dir_orig.mkdir()
            dir_out.mkdir()
            dir_ck.mkdir()

            for nome in ("Compativel", "ComP5Antigo93", "LegadoSemP5", "LegadoAbAv1", "NaoComp93", "NaoCompLegado", "EmAndamento"):
                (dir_orig / f"{nome}.tar.gpg").write_bytes(b"fake-tar")

            # 1) Compatível
            (dir_out / "Compativel.meta.json").write_text(
                json.dumps({"relatorio_reencode": {"parametros": params_atuais, "ganho_tar_percent": 25.0}}),
                encoding="utf-8",
            )

            # 2) Reencodado com P5=93 (atual=92 -> mais_flexivel) e 2/12 eps sem AV1
            p_93 = dict(params_atuais, min_vmaf_p5=93.0)
            (dir_out / "ComP5Antigo93.meta.json").write_text(
                json.dumps(
                    {
                        "relatorio_reencode": {
                            "parametros": p_93,
                            "ganho_tar_percent": 18.5,
                            "resumo_episodios": {"total": 12, "video_copiado_ou_mantido": 2},
                        }
                    }
                ),
                encoding="utf-8",
            )

            # 3) Reencodado nativo antigo sem chave min_vmaf_p5 (atual=92 -> mais_rigoroso)
            p_sem_p5 = dict(params_atuais)
            p_sem_p5.pop("min_vmaf_p5")
            (dir_out / "LegadoSemP5.meta.json").write_text(
                json.dumps({"relatorio_reencode": {"parametros": p_sem_p5, "ganho_tar_percent": 31.0}}),
                encoding="utf-8",
            )

            # 4) Legado ab-av1 (sem motor_busca_crf)
            (dir_out / "LegadoAbAv1.meta.json").write_text(
                json.dumps(
                    {
                        "relatorio_reencode": {
                            "parametros": {
                                "encoder_video": "libsvtav1",
                                "pix_fmt": "yuv420p10le",
                                "preset": 4,
                                "min_vmaf": 95.0,
                                "max_encoded_percent": 95.0,
                                "audio_bitrate_stereo_kbps": 160,
                                "audio_bitrate_surround_kbps": 256,
                                "min_tar_saving_percent": 1.0,
                            },
                            "ganho_tar_percent": 40.0,
                        }
                    }
                ),
                encoding="utf-8",
            )

            # 5) nao_compensou com P5=93 (atual=92 -> mais_flexivel)
            (dir_out / "NaoComp93.nao_compensou.json").write_text(
                json.dumps({"parametros": p_93, "motivo_nao_compensou": "P5 93 não passou"}),
                encoding="utf-8",
            )

            # 6) nao_compensou legado sem bloco parametros
            (dir_out / "NaoCompLegado.nao_compensou.json").write_text(
                json.dumps({"motivo_nao_compensou": "versao anterior"}),
                encoding="utf-8",
            )

            # 7) Reencodado divergente cujo original não está mais em dir_entrada
            (dir_out / "SemOriginal.meta.json").write_text(
                json.dumps({"relatorio_reencode": {"parametros": p_93, "ganho_tar_percent": 12.0}}),
                encoding="utf-8",
            )

            # 8) Checkpoint em andamento com 1 ep compatível, 1 ep P5=93 e 1 ep legado sem parametros
            ck_anime = dir_ck / "EmAndamento"
            ck_anime.mkdir()
            (ck_anime / "ep1.ep.json").write_text(json.dumps({"parametros": params_atuais, "report": {}}), encoding="utf-8")
            (ck_anime / "ep2.ep.json").write_text(json.dumps({"parametros": p_93, "report": {}}), encoding="utf-8")
            (ck_anime / "ep3.ep.json").write_text(json.dumps({"report": {}}), encoding="utf-8")

            summary = auditar_parametros_reencode(
                dir_entrada=dir_orig,
                dir_saida=dir_out,
                dir_checkpoint=dir_ck,
                config=cfg_atual,
            )

            self.assertEqual([i.nome_base for i in summary.compativeis], ["Compativel"])
            by_name = {i.nome_base: i for i in summary.itens}

            self.assertEqual(by_name["ComP5Antigo93"].direcao, "mais_flexivel")
            self.assertIn("min_vmaf_p5: 93 -> 92", by_name["ComP5Antigo93"].resumo_diferencas)
            self.assertIn("2/12 episódio(s)", by_name["ComP5Antigo93"].sugestao)

            self.assertEqual(by_name["LegadoSemP5"].direcao, "mais_rigoroso")
            self.assertIn("min_vmaf_p5: ausente (0) -> 92", by_name["LegadoSemP5"].resumo_diferencas)

            self.assertEqual(by_name["LegadoAbAv1"].direcao, "mais_rigoroso")
            self.assertIn("ab-av1 (legado)", by_name["LegadoAbAv1"].resumo_diferencas)

            self.assertEqual(by_name["NaoComp93"].direcao, "mais_flexivel")
            self.assertEqual(by_name["NaoCompLegado"].direcao, "legado_sem_parametros")
            self.assertTrue(by_name["NaoCompLegado"].sem_parametros_registrados)

            self.assertFalse(by_name["SemOriginal"].original_disponivel)
            self.assertNotIn("SemOriginal", summary.nomes_reprocessaveis())

            ck_entry = by_name["EmAndamento"]
            self.assertEqual(ck_entry.origem_registro, "checkpoint")
            self.assertEqual(ck_entry.checkpoint_total_episodios, 3)
            self.assertEqual(ck_entry.checkpoint_divergentes_episodios, 2)
            self.assertEqual(ck_entry.checkpoint_sem_parametros_episodios, 1)
            self.assertEqual(ck_entry.direcao, "mais_flexivel")

            flex_nomes = summary.nomes_reprocessaveis("mais_flexivel")
            self.assertEqual(flex_nomes, ["ComP5Antigo93", "EmAndamento", "NaoComp93"])

            rel_txt = formatar_relatorio_auditoria(summary, direcao_filtro="mais_flexivel")
            self.assertIn("ComP5Antigo93", rel_txt)
            self.assertIn("NaoComp93", rel_txt)
            self.assertNotIn("LegadoAbAv1", rel_txt)


class TestModulo03EndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.gnupg_home = self.root / ".gnupg"
        self.gnupg_home.mkdir(mode=0o700)
        self._env_patch = mock.patch.dict(
            os.environ,
            {"GNUPGHOME": str(self.gnupg_home)},
            clear=False,
        )
        self._env_patch.start()
        os.environ.pop("ANIME_CRYPTO_PASSPHRASE", None)

        self.dir_original = self.root / "Animes" / "original"
        self.dir_reencodados = self.root / "Animes" / "reencodados"
        self.dir_checkpoint = self.root / "Animes" / ".checkpoint_reencode"
        self.dir_trabalho = self.root / "work_reencode"
        self.dir_original.mkdir(parents=True)

        self.passphrase = "SenhaColab#2026!"
        self.env_file = self.root / "Animes" / ".env"
        self.env_file.write_text(
            f'ANIME_CRYPTO_PASSPHRASE="{self.passphrase}"\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _criar_tar_anime(
        self,
        nome_anime: str,
        episodios: list[tuple[str, str, str | None]],
        extras: dict[str, bytes] | None = None,
    ) -> Path:
        pasta_src = self.root / "src_animes" / nome_anime
        pasta_src.mkdir(parents=True, exist_ok=True)
        for ep_name, audio_codec, audio_bitrate in episodios:
            destino_ep = pasta_src / ep_name
            incluir_leg = destino_ep.suffix.lower() == ".mkv"
            _gerar_video_teste_mkv(
                destino_ep,
                audio_codec=audio_codec,
                audio_bitrate=audio_bitrate,
                duration_sec=3,
                incluir_legenda=incluir_leg,
            )
        for rel_extra, content in (extras or {}).items():
            alvo = pasta_src / rel_extra
            alvo.parent.mkdir(parents=True, exist_ok=True)
            alvo.write_bytes(content)

        tar_gpg = self.dir_original / f"{nome_anime}.tar.gpg"
        empacotar_e_criptografar_pasta(pasta_src, tar_gpg, self.passphrase)
        return tar_gpg

    def test_reencode_audio_opus_real_checkpoint_retomada_e_relatorio(self) -> None:
        # PCM gera ~576 KB de áudio em 3s; Opus 160k gera ~60 KB -> redução real garantida com ffmpeg!
        tar_orig = self._criar_tar_anime(
            "FrierenTeste",
            [
                ("ep01.mkv", "pcm_s16le", None),
                ("ep02.mkv", "pcm_s16le", None),
            ],
            extras={"info/notas.txt": b"metadata preservada"},
        )
        orig_size = tar_orig.stat().st_size

        # Simula busca nativa informando que vídeo não precisa reencodar (cai no fallback copy vídeo + Opus 160k real)
        # e simula queda do Colab no 2º episódio na 1ª tentativa!
        chamadas_busca: list[str] = []

        def crf_runner_com_queda(video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> CrfSearchResult:
            chamadas_busca.append(video_path.name)
            if video_path.name == "ep02.mkv" and len(chamadas_busca) == 2:
                raise RuntimeError("Simulacao: sessao do Google Colab desconectou!")
            return CrfSearchResult(
                sucesso=False,
                vmaf=95.2,
                vmaf_pior_amostra_harmonico=95.2,
                amostras_avaliadas=18,
                predicted_percent=104.5,
                motivo_falha="busca nativa: VMAF 95 excederia 95% neste clipe de teste",
            )

        # Execução 1: ep01 conclui e grava checkpoint criptografado; ep02 falha
        rc1 = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.env_file),
                "--apenas",
                "FrierenTeste.tar",
            ],
            crf_search_runner=crf_runner_com_queda,
        )
        self.assertEqual(rc1, 1)

        ck_dir = self.dir_checkpoint / "FrierenTeste"
        self.assertTrue(ck_dir.is_dir())
        # Apenas arquivos criptografados (.bin.gpg) e JSON no checkpoint — zero .mkv em texto claro!
        self.assertEqual(len(list(ck_dir.glob("*.bin.gpg"))), 1)
        self.assertEqual(len(list(ck_dir.glob("*.mkv"))), 0)

        # Execução 2: retoma do checkpoint (ep01 NÃO roda busca de novo!), finaliza ep02 e gera .tar.gpg
        rc2 = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.env_file),
            ],
            crf_search_runner=crf_runner_com_queda,
        )
        self.assertEqual(rc2, 0)
        # ep01 foi chamado só 1 vez (retomado do checkpoint na 2ª execução); ep02 foi tentado 2 vezes
        self.assertEqual(chamadas_busca.count("ep01.mkv"), 1)
        self.assertEqual(chamadas_busca.count("ep02.mkv"), 2)

        # Original intacto e checkpoint limpo
        self.assertTrue(tar_orig.is_file())
        self.assertFalse(ck_dir.exists())

        # Verifica saída em reencodados/
        saida_gpg = self.dir_reencodados / "FrierenTeste.tar.gpg"
        saida_meta = self.dir_reencodados / "FrierenTeste.meta.json"
        self.assertTrue(saida_gpg.is_file())
        self.assertTrue(saida_meta.is_file())
        self.assertLess(saida_gpg.stat().st_size, orig_size)

        meta = json.loads(saida_meta.read_text(encoding="utf-8"))
        rel = meta["relatorio_reencode"]
        self.assertGreater(rel["ganho_tar_bytes"], 0)
        self.assertGreater(rel["ganho_tar_percent"], 10.0)
        self.assertEqual(rel["parametros"]["motor_busca_crf"], "nativo_vmaf_harmonico_pior_amostra")
        self.assertEqual(rel["parametros"]["min_vmaf_p5"], 92.0)
        self.assertEqual(rel["parametros"]["svt_params"], "tune=0")
        self.assertEqual(rel["parametros"]["sample_percent"], 15.0)
        self.assertEqual(rel["parametros"]["min_crf"], 14)
        self.assertEqual(rel["parametros"]["max_crf"], 35)
        self.assertEqual(len(rel["episodios"]), 2)
        self.assertEqual(rel["episodios"][0]["avaliacao_audio"][0]["codec_depois"], "opus")
        self.assertEqual(rel["episodios"][0]["vmaf_pior_amostra_harmonico"], 95.2)
        self.assertEqual(rel["episodios"][0]["amostras_avaliadas"], 18)

        # Descriptografa e extrai o .tar.gpg final para validar integridade completa
        extracao = self.root / "verificacao_final"
        descriptografar_e_extrair_tar(saida_gpg, extracao, self.passphrase)
        pasta_rest = extracao / "FrierenTeste"
        self.assertEqual((pasta_rest / "info/notas.txt").read_bytes(), b"metadata preservada")
        info_ep1 = probe_media(pasta_rest / "ep01.mkv")
        self.assertEqual(info_ep1.audio_streams[0].codec_name, "opus")
        self.assertEqual(info_ep1.subtitle_count, 1)

        # Verifica relatórios consolidados
        rel_md = (self.dir_reencodados / "relatorio_reencode.md").read_text(encoding="utf-8")
        self.assertIn("FrierenTeste", rel_md)
        self.assertIn("reencodado", rel_md)
        self.assertIn("VMAF 95 excederia 95%", rel_md)

    def test_tar_que_nao_compensa_nao_grava_copia_e_registra_motivo(self) -> None:
        # Episódio já com áudio Opus 128k (<=160k -> copy) e busca recusando vídeo -> nada compensa!
        self._criar_tar_anime(
            "JaCompactado",
            [("ep01.mkv", "libopus", "128k")],
        )

        def crf_fail(_video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> CrfSearchResult:
            return CrfSearchResult(
                sucesso=False,
                motivo_falha="busca nativa: vídeo já altamente comprimido (VMAF 95 ficaria em 112%)",
            )

        rc = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.env_file),
            ],
            crf_search_runner=crf_fail,
        )
        self.assertEqual(rc, 0)
        # Não deve gravar .tar.gpg inútil, apenas .nao_compensou.json
        self.assertFalse((self.dir_reencodados / "JaCompactado.tar.gpg").exists())
        nc_file = self.dir_reencodados / "JaCompactado.nao_compensou.json"
        self.assertTrue(nc_file.is_file())
        nc_data = json.loads(nc_file.read_text(encoding="utf-8"))
        self.assertIn("Nenhum episódio obteve redução", nc_data["motivo_nao_compensou"])
        self.assertEqual(nc_data["parametros"]["min_vmaf"], 95.0)
        self.assertEqual(nc_data["parametros"]["min_vmaf_p5"], 92.0)
        self.assertTrue(
            any("112%" in av for av in nc_data["avisos_nao_compensou"]),
            msg=str(nc_data["avisos_nao_compensou"]),
        )

        # Relatório consolidado lista o motivo
        rel_md = (self.dir_reencodados / "relatorio_reencode.md").read_text(encoding="utf-8")
        self.assertIn("JaCompactado", rel_md)
        self.assertIn("nao_compensou", rel_md)

        # Segunda execução pula automaticamente sem chamar busca
        chamado = False

        def crf_nao_deve_rodar(*_args):
            nonlocal chamado
            chamado = True
            return crf_fail(*_args)

        rc_skip = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.env_file),
            ],
            crf_search_runner=crf_nao_deve_rodar,
        )
        self.assertEqual(rc_skip, 0)
        self.assertFalse(chamado)

    def test_dry_run_sem_senha(self) -> None:
        self._criar_tar_anime("TesteDry", [("ep01.mkv", "pcm_s16le", None)])
        rc = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.root / "inexistente.env"),
                "--dry-run",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.dir_reencodados / "TesteDry.tar.gpg").exists())

    def test_subpastas_aninhadas_mesmo_nome_checkpoint_disco_e_relatorio(self) -> None:
        tar_orig = self._criar_tar_anime(
            "ColecaoComSubpastas",
            [
                ("Filmes/Extra/filme01.mov", "pcm_s16le", None),
                ("Temporada 1/ep01.mkv", "pcm_s16le", None),
                ("Temporada 2/ep01.mkv", "pcm_s16le", None),
            ],
            extras={
                "Temporada 1/legendas/pt.srt": b"1\n00:00:00,000 --> 00:00:01,000\nOi\n",
                "README_FANSUB.txt": b"info raiz",
            },
        )
        orig_size = tar_orig.stat().st_size

        chamadas_busca: list[str] = []

        def crf_runner_com_queda(video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> CrfSearchResult:
            rel_tag = f"{video_path.parent.name}/{video_path.name}"
            chamadas_busca.append(rel_tag)
            # Simula queda do Colab no 3º episódio (Temporada 2/ep01.mkv) na 1ª tentativa
            if rel_tag == "Temporada 2/ep01.mkv" and chamadas_busca.count(rel_tag) == 1:
                raise RuntimeError("Simulacao: queda do Colab no meio de multiplas subpastas!")
            return CrfSearchResult(
                sucesso=False,
                motivo_falha="busca nativa: fallback áudio Opus no teste",
            )

        base_args = [
            "--dir-entrada",
            str(self.dir_original),
            "--dir-saida",
            str(self.dir_reencodados),
            "--dir-checkpoint",
            str(self.dir_checkpoint),
            "--dir-trabalho",
            str(self.dir_trabalho),
            "--env",
            str(self.env_file),
        ]

        # Execução 1: conclui Filmes/Extra/filme01.mov e Temporada 1/ep01.mkv; falha em Temporada 2/ep01.mkv
        rc1 = MODULO_03.run_cli(base_args, crf_search_runner=crf_runner_com_queda)
        self.assertEqual(rc1, 1)

        ck_dir = self.dir_checkpoint / "ColecaoComSubpastas"
        self.assertEqual(len(list(ck_dir.glob("*.bin.gpg"))), 2)

        # Execução 2: retoma sem reler SHA-256 dos checkpoints (reencoder._sha256_file não deve ser chamado!)
        import reencoder as reencoder_mod

        with mock.patch.object(
            reencoder_mod,
            "_sha256_file",
            side_effect=AssertionError("_sha256_file não deve ser chamado na retomada/passagem única!"),
        ):
            rc2 = MODULO_03.run_cli(base_args, crf_search_runner=crf_runner_com_queda)
        self.assertEqual(rc2, 0)

        # Filmes/Extra e Temporada 1 não foram reprocessados na 2ª execução!
        self.assertEqual(chamadas_busca.count("Extra/filme01.mov"), 1)
        self.assertEqual(chamadas_busca.count("Temporada 1/ep01.mkv"), 1)
        self.assertEqual(chamadas_busca.count("Temporada 2/ep01.mkv"), 2)

        saida_gpg = self.dir_reencodados / "ColecaoComSubpastas.tar.gpg"
        saida_meta = self.dir_reencodados / "ColecaoComSubpastas.meta.json"
        self.assertTrue(saida_gpg.is_file())
        self.assertTrue(saida_meta.is_file())
        self.assertLess(saida_gpg.stat().st_size, orig_size)
        self.assertFalse(ck_dir.exists())

        # Verifica extração preservando toda a hierarquia de subpastas e arquivos auxiliares
        extracao = self.root / "verificacao_subpastas"
        descriptografar_e_extrair_tar(saida_gpg, extracao, self.passphrase)
        pasta_rest = extracao / "ColecaoComSubpastas"

        self.assertTrue((pasta_rest / "Filmes/Extra/filme01.mkv").is_file())
        self.assertTrue((pasta_rest / "Temporada 1/ep01.mkv").is_file())
        self.assertTrue((pasta_rest / "Temporada 2/ep01.mkv").is_file())
        self.assertEqual(
            (pasta_rest / "Temporada 1/legendas/pt.srt").read_bytes(),
            b"1\n00:00:00,000 --> 00:00:01,000\nOi\n",
        )
        self.assertEqual((pasta_rest / "README_FANSUB.txt").read_bytes(), b"info raiz")
        self.assertEqual(probe_media(pasta_rest / "Filmes/Extra/filme01.mkv").audio_streams[0].codec_name, "opus")
        self.assertEqual(probe_media(pasta_rest / "Temporada 1/ep01.mkv").audio_streams[0].codec_name, "opus")
        self.assertEqual(probe_media(pasta_rest / "Temporada 2/ep01.mkv").audio_streams[0].codec_name, "opus")

        # Verifica resumo_subpastas no .meta.json e no relatorio_reencode.md
        meta = json.loads(saida_meta.read_text(encoding="utf-8"))
        sub_list = meta["relatorio_reencode"]["resumo_subpastas"]
        sub_names = [s["subpasta"] for s in sub_list]
        self.assertEqual(sub_names, ["Filmes/Extra", "Temporada 1", "Temporada 2"])
        for sub_entry in sub_list:
            self.assertEqual(sub_entry["total_episodios"], 1)
            self.assertGreater(sub_entry["ganho_bytes"], 0)

        rel_md = (self.dir_reencodados / "relatorio_reencode.md").read_text(encoding="utf-8")
        self.assertIn("## Detalhamento por Subpasta", rel_md)
        self.assertIn("Filmes/Extra", rel_md)
        self.assertIn("Temporada 1", rel_md)
        self.assertIn("Temporada 2", rel_md)

    def test_cli_auditar_e_reprocessar_divergentes_seletivamente(self) -> None:
        self._criar_tar_anime("AnimeAtual", [("ep01.mkv", "pcm_s16le", None)])
        self._criar_tar_anime("AnimeP5Antigo", [("ep01.mkv", "pcm_s16le", None)])

        chamadas: list[tuple[str, float]] = []

        def crf_fake(video_path: Path, cfg: EncodeConfig, _tmp: Path) -> CrfSearchResult:
            chamadas.append((video_path.parent.name, cfg.min_vmaf_p5))
            return CrfSearchResult(
                sucesso=False,
                motivo_falha="busca nativa: fallback áudio Opus no teste de auditoria",
            )

        base_common = [
            "--dir-entrada",
            str(self.dir_original),
            "--dir-saida",
            str(self.dir_reencodados),
            "--dir-checkpoint",
            str(self.dir_checkpoint),
            "--dir-trabalho",
            str(self.dir_trabalho),
            "--env",
            str(self.env_file),
        ]

        # 1) Processa AnimeAtual com P5=92 e AnimeP5Antigo com P5=93
        self.assertEqual(
            MODULO_03.run_cli([*base_common, "--min-vmaf-p5", "92", "--apenas", "AnimeAtual"], crf_search_runner=crf_fake),
            0,
        )
        self.assertEqual(
            MODULO_03.run_cli([*base_common, "--min-vmaf-p5", "93", "--apenas", "AnimeP5Antigo"], crf_search_runner=crf_fake),
            0,
        )
        chamadas.clear()

        # 2) --auditar-parametros não precisa de senha e não reprocessa ninguém
        rc_audit = MODULO_03.run_cli(
            [
                "--dir-entrada",
                str(self.dir_original),
                "--dir-saida",
                str(self.dir_reencodados),
                "--dir-checkpoint",
                str(self.dir_checkpoint),
                "--dir-trabalho",
                str(self.dir_trabalho),
                "--env",
                str(self.root / "inexistente.env"),
                "--min-vmaf-p5",
                "92",
                "--auditar-parametros",
            ],
            crf_search_runner=crf_fake,
        )
        self.assertEqual(rc_audit, 0)
        self.assertEqual(chamadas, [])

        # 3) --reprocessar-divergentes --auditar-direcao mais_flexivel refaz APENAS AnimeP5Antigo com P5=92
        rc_reproc = MODULO_03.run_cli(
            [
                *base_common,
                "--min-vmaf-p5",
                "92",
                "--reprocessar-divergentes",
                "--auditar-direcao",
                "mais_flexivel",
            ],
            crf_search_runner=crf_fake,
        )
        self.assertEqual(rc_reproc, 0)
        self.assertEqual(chamadas, [("AnimeP5Antigo", 92.0)])

        # 4) Após reprocessar, auditoria com P5=92 não encontra mais nenhum divergente!
        summary_pos = auditar_parametros_reencode(
            dir_entrada=self.dir_original,
            dir_saida=self.dir_reencodados,
            dir_checkpoint=self.dir_checkpoint,
            config=EncodeConfig(min_vmaf=95.0, min_vmaf_p5=92.0),
        )
        self.assertEqual(summary_pos.divergentes, [])
        self.assertEqual(len(summary_pos.compativeis), 2)


if __name__ == "__main__":
    unittest.main()
