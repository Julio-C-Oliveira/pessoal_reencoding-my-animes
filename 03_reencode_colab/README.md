# Módulo 03 — Reencode AV1 (Busca Nativa VMAF) + Opus no Google Colab

Processa um a um os arquivos `.tar.gpg` de `Animes/original` no Google Drive, executa uma **busca binária nativa de CRF** (`ffmpeg` + `libsvtav1` 10-bit `tune=0` + `libvmaf`) exigindo **piso VMAF harmônico >= 95 em todas as amostras**, converte áudio para Opus, mantém **checkpoint criptografado por episódio** (para sobreviver a quedas de sessão do Colab), empacota em `.tar` puro + GPG AES-256 e salva em `Animes/reencodados`.

## Como funciona por `.tar.gpg`

1. **Idempotência**: pula automaticamente animes já presentes em `Animes/reencodados/<Anime>.tar.gpg` + `.meta.json`, ou já marcados em `<Anime>.nao_compensou.json` (use `--force` para reprocessar). `Animes/original` nunca é alterado.
2. **Descriptografia em streaming e diagnóstico inicial**: extrai o `.tar.gpg` direto para o disco local rápido (`/content/work_reencode`) usando a senha `ANIME_CRYPTO_PASSPHRASE` do `.env`, percorre recursivamente todas as subpastas (preservando a hierarquia completa no `.tar.gpg` final e evitando colisões de saída na mesma subpasta), exibe resumo do ambiente (CPU, RAM, GPU, espaço livre), faz um raio-X agrupado por subpasta (codecs, resoluções, checkpoints e estimativa de tempo ponderada por duração × resolução) e mostra o progresso em tempo real da busca de CRF e do `ffmpeg`.
3. **Decisão por episódio (`crf_search.py` + `encoder.py`)**:
   - **Vídeo**:
     - Se já for AV1, pula o reencode de vídeo e registra aviso.
     - Caso contrário, roda a busca binária nativa (`libsvtav1` 10-bit `yuv420p10le`, `preset 4`, `--svt-params tune=0`, faixa CRF `14..35`, `--min-vmaf 95`, `--min-vmaf-p5 92`, `--max-encoded-percent 95`, amostragem proporcional de **15%** em trechos de **12s**, mín. 4 / máx. 36 amostras, com *short-circuit* e ordenação adaptativa das amostras mais difíceis).
     - Exige que **todas as amostras** atinjam **VMAF harmônico >= 95** e **P5 >= 92** (modelo `vmaf_v0.6.1`, ou `vmaf_4k_v0.6.1` automático acima de 1440p) dentro do limite de 95% do tamanho do stream de vídeo original; caso contrário, registra o **motivo exato** nos avisos, copia o stream de vídeo original (`-c:v copy`) e converte apenas o áudio.
   - **Áudio e Container (MKV)**:
     - Preserva **todas** as faixas de áudio, legendas (`.ass`/`.srt`/PGS), fontes embutidas (`attachments`), capítulos e arquivos auxiliares (`.nfo`, capas, legendas externas).
     - Converte cada faixa para **Opus 160k** (mono/stereo <= 2 canais) ou **Opus 256k** (5.1+ / > 2 canais); faixas que já estiverem em Opus <= alvo são copiadas sem perda.
     - Avalia cada faixa de áudio (antes vs depois: codec, canais, bitrate, tamanho estimado) e alerta caso ocorra transcode *lossy → lossy* com bitrate original inferior ao alvo.
   - **Proteção contra aumento de tamanho**: se o episódio resultante ficar maior ou igual ao original, ele é descartado e o arquivo original é mantido com aviso detalhado.
4. **Checkpoint criptografado por episódio e economia de disco**:
   - Cada episódio concluído é salvo criptografado (GPG AES-256 `-z 0`) com SHA-256 em `Animes/.checkpoint_reencode/<Anime>/` (chave baseada no caminho relativo completo, sem colisão entre subpastas) e o vídeo original extraído é removido imediatamente de `/content/work_reencode` para reduzir o pico de disco.
   - Nenhum vídeo sem criptografia toca o Google Drive.
   - Se o Colab desconectar no meio de uma coleção grande, a retomada valida checkpoints por metadados/tamanho (sem reler GBs no Drive) e confere o SHA-256 em passagem única durante a remontagem final (limpando automaticamente eventual checkpoint corrompido).
5. **Decisão final do `.tar` e Relatórios**:
   - Se o `.tar` inteiro **compensou** (ganho real >= `--min-ganho-percent`, padrão `1.0%`): remonta os episódios do checkpoint + arquivos auxiliares preservando todas as subpastas, empacota em `.tar` puro (`--sort=name`) + GPG AES-256, grava atomicamente em `Animes/reencodados/<Anime>.tar.gpg` + `<Anime>.meta.json` (com economia total e `resumo_subpastas`, CRF/VMAF, áudio e avisos) e limpa o checkpoint.
   - Se o `.tar` inteiro **não compensou**: **não** grava cópia inútil em `reencodados/` — grava `<Anime>.nao_compensou.json` explicando o motivo exato e limpa o checkpoint.
   - Atualiza `Animes/reencodados/relatorio_reencode.md` e `relatorio_reencode.json` com a tabela de ganhos de todos os `.tar`, detalhamento por subpasta (quando houver subpastas) e a seção de avisos.

## Como usar no Google Colab

1. Coloque um arquivo `.env` no Google Drive em `Animes/.env` contendo a mesma senha do Módulo 01:
   ```dotenv
   ANIME_CRYPTO_PASSPHRASE=sua-senha-forte-aqui
   ```
2. Abra `03_reencode_colab/colab_reencode.ipynb` no Google Colab (via GitHub ou subindo o `.ipynb` para o Drive).
3. Execute as células em ordem:
   - Célula 1: monta o Drive.
   - Célula 2: instala `gpg` e `ffmpeg` (com `libsvtav1` + `libvmaf` + `libopus`).
   - Célula 3: clona o repositório (ou aponta para uma cópia no Drive).
   - Célula 4: ajusta os parâmetros e roda `--dry-run`.
   - Célula 5: teste dedicado com `[Aenianos] Amagi Brilliant Park + Especiais [BD][1080p][Completo].tar`.
   - Célula 6: executa o reencode completo.
   - Célula 7: exibe o relatório consolidado `relatorio_reencode.md`.
   - Célula 8: audita os parâmetros usados nos arquivos já processados (`.meta.json`, `.nao_compensou.json` e checkpoints `.ep.json`) contra a configuração atual, sugere reanálises e permite reprocessar os divergentes opcionalmente (`REPROCESSAR_DIVERGENTES = True`).

## Uso via CLI (Colab ou qualquer Linux local)

```bash
python3 03_reencode_colab/main.py \
  --dir-entrada /content/drive/MyDrive/Animes/original \
  --dir-saida /content/drive/MyDrive/Animes/reencodados \
  --dir-checkpoint /content/drive/MyDrive/Animes/.checkpoint_reencode \
  --dir-trabalho /content/work_reencode \
  --env /content/drive/MyDrive/Animes/.env \
  --preset 4 \
  --min-vmaf 95 \
  --min-vmaf-p5 92 \
  --min-crf 14 \
  --max-crf 35 \
  --svt-params tune=0 \
  --sample-percent 15 \
  --sample-duration 12 \
  --min-samples 4 \
  --max-samples 36 \
  --max-encoded-percent 95 \
  --audio-bitrate-stereo 160 \
  --audio-bitrate-surround 256
```

Para testar em apenas um anime específico:
```bash
python3 03_reencode_colab/main.py --apenas "NomeDoAnime"
```

Para auditar quais arquivos foram analisados sob outros parâmetros (sem alterar nada e sem exigir senha):
```bash
python3 03_reencode_colab/main.py --auditar-parametros
```

Para auditar e já reprocessar automaticamente (com `--force`) apenas os divergentes — por exemplo, somente aqueles em que a configuração atual ficou mais flexível (`--auditar-direcao mais_flexivel`):
```bash
python3 03_reencode_colab/main.py --reprocessar-divergentes --auditar-direcao mais_flexivel
```
