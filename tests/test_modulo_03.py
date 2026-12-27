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

from encoder import (  # noqa: E402
    AbAv1SearchResult,
    EncodeConfig,
    build_ab_av1_command,
    build_ffmpeg_command,
    parse_ab_av1_output,
    planejar_faixas_audio,
)
from media_probe import AudioStreamInfo, probe_media  # noqa: E402
from reencoder import (  # noqa: E402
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
    def test_parse_ab_av1_success_and_failure(self) -> None:
        ok = parse_ab_av1_output(
            0,
            "crf 26.5 VMAF 95.42 predicted video stream size 412.50 MiB (48.5%) taking 12 minutes\n",
            "",
        )
        self.assertTrue(ok.sucesso)
        self.assertEqual(ok.crf, 26.5)
        self.assertEqual(ok.vmaf, 95.42)
        self.assertEqual(ok.predicted_percent, 48.5)

        fail = parse_ab_av1_output(
            1,
            "",
            "crf 18 VMAF 94.10 (108%)\nError: Failed to find a suitable crf\n",
        )
        self.assertFalse(fail.sucesso)
        self.assertIsNotNone(fail.motivo_falha)
        assert fail.motivo_falha is not None
        self.assertIn("Failed to find a suitable crf", fail.motivo_falha)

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
        self.assertIn("-mapping_family:a:1", cmd)
        self.assertIn("-c:a:2", cmd)
        self.assertIn("-c:s", cmd)
        self.assertIn("-c:t", cmd)

        ab_cmd = build_ab_av1_command(Path("in.mkv"), cfg, Path("/tmp/ab"))
        self.assertIn("--min-vmaf", ab_cmd)
        self.assertIn("95", ab_cmd)
        self.assertIn("--max-encoded-percent", ab_cmd)

    def test_notebook_colab_eh_json_valido(self) -> None:
        nb_path = MOD_03_DIR / "colab_reencode.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertEqual(nb["nbformat"], 4)
        self.assertGreaterEqual(len(nb["cells"]), 6)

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

        # Simula ab-av1 informando que vídeo não precisa reencodar (cai no fallback copy vídeo + Opus 160k real)
        # e simula queda do Colab no 2º episódio na 1ª tentativa!
        chamadas_ab: list[str] = []

        def ab_runner_com_queda(video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> AbAv1SearchResult:
            chamadas_ab.append(video_path.name)
            if video_path.name == "ep02.mkv" and len(chamadas_ab) == 2:
                raise RuntimeError("Simulacao: sessao do Google Colab desconectou!")
            return AbAv1SearchResult(
                sucesso=False,
                motivo_falha="ab-av1: VMAF 95 excederia 95% neste clipe de teste",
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
            ],
            ab_av1_runner=ab_runner_com_queda,
        )
        self.assertEqual(rc1, 1)

        ck_dir = self.dir_checkpoint / "FrierenTeste"
        self.assertTrue(ck_dir.is_dir())
        # Apenas arquivos criptografados (.bin.gpg) e JSON no checkpoint — zero .mkv em texto claro!
        self.assertEqual(len(list(ck_dir.glob("*.bin.gpg"))), 1)
        self.assertEqual(len(list(ck_dir.glob("*.mkv"))), 0)

        # Execução 2: retoma do checkpoint (ep01 NÃO roda ab-av1 de novo!), finaliza ep02 e gera .tar.gpg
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
            ab_av1_runner=ab_runner_com_queda,
        )
        self.assertEqual(rc2, 0)
        # ep01 foi chamado só 1 vez (retomado do checkpoint na 2ª execução); ep02 foi tentado 2 vezes
        self.assertEqual(chamadas_ab.count("ep01.mkv"), 1)
        self.assertEqual(chamadas_ab.count("ep02.mkv"), 2)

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
        self.assertEqual(len(rel["episodios"]), 2)
        self.assertEqual(rel["episodios"][0]["avaliacao_audio"][0]["codec_depois"], "opus")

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
        # Episódio já com áudio Opus 128k (<=160k -> copy) e ab-av1 recusando vídeo -> nada compensa!
        self._criar_tar_anime(
            "JaCompactado",
            [("ep01.mkv", "libopus", "128k")],
        )

        def ab_fail(_video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> AbAv1SearchResult:
            return AbAv1SearchResult(
                sucesso=False,
                motivo_falha="ab-av1: vídeo já altamente comprimido (VMAF 95 ficaria em 112%)",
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
            ab_av1_runner=ab_fail,
        )
        self.assertEqual(rc, 0)
        # Não deve gravar .tar.gpg inútil, apenas .nao_compensou.json
        self.assertFalse((self.dir_reencodados / "JaCompactado.tar.gpg").exists())
        nc_file = self.dir_reencodados / "JaCompactado.nao_compensou.json"
        self.assertTrue(nc_file.is_file())
        nc_data = json.loads(nc_file.read_text(encoding="utf-8"))
        self.assertIn("Nenhum episódio obteve redução", nc_data["motivo_nao_compensou"])
        self.assertTrue(
            any("112%" in av for av in nc_data["avisos_nao_compensou"]),
            msg=str(nc_data["avisos_nao_compensou"]),
        )

        # Relatório consolidado lista o motivo
        rel_md = (self.dir_reencodados / "relatorio_reencode.md").read_text(encoding="utf-8")
        self.assertIn("JaCompactado", rel_md)
        self.assertIn("nao_compensou", rel_md)

        # Segunda execução pula automaticamente sem chamar ab-av1
        chamado = False

        def ab_nao_deve_rodar(*_args):
            nonlocal chamado
            chamado = True
            return ab_fail(*_args)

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
            ab_av1_runner=ab_nao_deve_rodar,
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

        chamadas_ab: list[str] = []

        def ab_runner_com_queda(video_path: Path, _cfg: EncodeConfig, _tmp: Path) -> AbAv1SearchResult:
            rel_tag = f"{video_path.parent.name}/{video_path.name}"
            chamadas_ab.append(rel_tag)
            # Simula queda do Colab no 3º episódio (Temporada 2/ep01.mkv) na 1ª tentativa
            if rel_tag == "Temporada 2/ep01.mkv" and chamadas_ab.count(rel_tag) == 1:
                raise RuntimeError("Simulacao: queda do Colab no meio de multiplas subpastas!")
            return AbAv1SearchResult(
                sucesso=False,
                motivo_falha="ab-av1: fallback áudio Opus no teste",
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
        rc1 = MODULO_03.run_cli(base_args, ab_av1_runner=ab_runner_com_queda)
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
            rc2 = MODULO_03.run_cli(base_args, ab_av1_runner=ab_runner_com_queda)
        self.assertEqual(rc2, 0)

        # Filmes/Extra e Temporada 1 não foram reprocessados na 2ª execução!
        self.assertEqual(chamadas_ab.count("Extra/filme01.mov"), 1)
        self.assertEqual(chamadas_ab.count("Temporada 1/ep01.mkv"), 1)
        self.assertEqual(chamadas_ab.count("Temporada 2/ep01.mkv"), 2)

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


if __name__ == "__main__":
    unittest.main()
