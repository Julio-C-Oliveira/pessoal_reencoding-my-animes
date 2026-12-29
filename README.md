# Reencoding My Animes

Pipeline modular em Python 3 para empacotar, criptografar, enviar ao Google Drive, reencodar coleções de animes em AV1 + Opus (no Google Colab ou Linux local), limpar os originais localmente com segurança e baixar os reencodados sob demanda.

## Visão Geral do Pipeline

```text
Pastas locais de animes (config/pastas.json)
        │
        ▼
[Módulo 01] tar puro (sem compressão) | gpg AES-256 (-z 0) + SHA-256/MD5
        │  grava em 02_upload_google_drive/entrada/
        ▼
[Módulo 02] Upload resumível (OAuth 2.0 + MD5) para Google Drive: Animes/original/
        │  move confirmados para 02_upload_google_drive/enviados/
        │  grava em registro/historico_envios.json (status: "enviado")
        ├──────────────────────────────────────────────────────────┐
        ▼                                                          ▼
[Módulo 04] Limpeza local segura                        [Módulo 03] Google Colab / Linux
  • Reconfirma tamanho + MD5 na API do Drive              • Extrai Animes/original/*.tar.gpg
  • Remove pasta original + .tar.gpg local                • Busca nativa VMAF (SVT-AV1 10-bit) + Opus
  • Arquiva .meta.json em registro/metas/                 • Checkpoint criptografado por episódio
  • Marca "limpo" em registro/historico_envios.json       • Salva em Animes/reencodados/ + relatórios
                                                                  │
                                                                  ▼
                                                        [Módulo 05] Download sob demanda (streaming)
                                                          • Lista Animes/reencodados/ no Drive
                                                          • Escolhe anime e 1 episódio ou todos
                                                          • Descriptografa em streaming (sem .tar.gpg)
                                                          • Salva em 05_download_reencodados/animes_baixados/
```

## Estrutura do Repositório

```text
pessoal_reencoding-my-animes/
├── 01_empacotar_criptografar/   # Módulo 01: .tar puro (sem compressão) + GPG AES-256 em streaming
├── 02_upload_google_drive/      # Módulo 02: Upload resumível para Google Drive (Animes/original)
│   ├── entrada/                 # Saída padrão do Módulo 01 / fila de upload do Módulo 02
│   ├── enviados/                # Arquivos locais movidos após confirmação + MD5 no Google Drive
│   └── state/                   # token.json (OAuth) e sessions.json (retomada de upload)
├── 03_reencode_colab/           # Módulo 03: Reencode AV1 (busca nativa VMAF) + Opus -> Animes/reencodados
│   └── colab_reencode.ipynb     # Notebook pronto para executar no Google Colab
├── 04_limpeza_local/            # Módulo 04: Limpeza segura de originais + .tar.gpg após confirmar no Drive
├── 05_download_reencodados/     # Módulo 05: Download interativo em streaming de Animes/reencodados
│   └── animes_baixados/         # Destino local dos episódios/animes descriptografados (no .gitignore)
├── registro/                    # Registro local permanente (local, no .gitignore)
│   ├── historico_envios.json    # Histórico de envios e itens já limpos (evita reprocessamento)
│   └── metas/                   # Arquivos .meta.json preservados após limpeza do Módulo 04
├── shared/                      # Utilitários compartilhados (.env, config JSON, logging, registry)
├── config/
│   ├── pastas.example.json      # Modelo de configuração (versionado)
│   ├── pastas.json              # Lista ativa de pastas a processar (local, no .gitignore)
│   └── historico/               # Histórico automático dos JSONs já concluídos com sucesso
├── tests/                       # Testes automatizados (unittest — Módulos 01 a 05)
├── requirements.txt             # Dependências dos Módulos 02, 04 e 05 (Google Drive OAuth + requests)
├── .env.example                 # Modelo de variáveis de ambiente
└── .gitignore
```

## Pré-requisitos

- **Python 3.10+**
- **Módulo 01**: `tar` (GNU tar) e `gpg` (GnuPG 2.x) — sem dependências Python externas
- **Módulos 02, 04 e 05**: dependências de `requirements.txt` em um `.venv` (`google-auth`, `google-auth-oauthlib`, `requests`) — o Módulo 05 também usa `gpg` no `PATH`
- **Módulo 03**: `tar`, `gpg` e `ffmpeg` / `ffprobe` (com `libsvtav1`, `libvmaf` e `libopus`) — instalados automaticamente pela Célula 2 de `03_reencode_colab/colab_reencode.ipynb` no Google Colab (ou necessários no `PATH` para execução local)

## Fluxo Completo (Módulos 01 → 02 → 04 / 03 → 05)

### 1. Preparar ambiente e credenciais
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp config/pastas.example.json config/pastas.json
```
Edite `.env` definindo `ANIME_CRYPTO_PASSPHRASE`, `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` (pode reaproveitar as credenciais OAuth do `pessoal_backup-disco-servidor`) e preencha `config/pastas.json` com os caminhos das pastas dos animes.

### 2. Autorizar o Google Drive (apenas 1 vez)
```bash
python3 02_upload_google_drive/main.py auth
```
Salva o token OAuth em `02_upload_google_drive/state/token.json` (usado pelos Módulos 02, 04 e 05). Use `--no-browser` em ambientes sem interface gráfica.

### 3. Módulo 01 — Empacotar e criptografar
```bash
python3 01_empacotar_criptografar/main.py --dry-run
python3 01_empacotar_criptografar/main.py
```
- Gera `<nome>.tar.gpg` e `<nome>.meta.json` (com SHA-256 e MD5 calculados em passagem única) em `02_upload_google_drive/entrada/`.
- Quando **100% do lote** termina sem erros, arquiva uma cópia do JSON em `config/historico/` e zera `"pastas": []` em `config/pastas.json` (use `--manter-json` para desativar).

### 4. Módulo 02 — Upload para `Animes/original` no Google Drive
```bash
python3 02_upload_google_drive/main.py status
python3 02_upload_google_drive/main.py upload --dry-run
python3 02_upload_google_drive/main.py upload
```
- Faz upload resumível em blocos (retomável via `state/sessions.json`), checa cota livre e valida **tamanho + MD5** retornados pelo Google Drive.
- Após confirmar cada pacote, atualiza e envia o `.meta.json`, move os arquivos locais para `02_upload_google_drive/enviados/` e registra o envio em `registro/historico_envios.json`.

### 5. Módulo 04 — Limpeza local segura (após upload confirmado)
Pode ser executado logo após o Módulo 02 para liberar espaço no disco local:
```bash
# Ver histórico de pendentes vs já limpos
python3 04_limpeza_local/main.py --status

# Simular limpeza (modo padrão: reconfirma integridade no Drive sem apagar nada)
python3 04_limpeza_local/main.py

# Executar limpeza real (exige digitar 'SIM' para confirmar)
python3 04_limpeza_local/main.py --executar
```
- Reconfirma na API do Google Drive se o arquivo existe, não está na lixeira e bate tamanho + MD5 antes de apagar a pasta original e o `.tar.gpg` local.
- Arquiva o `.meta.json` em `registro/metas/` e marca o item como `"limpo"` em `registro/historico_envios.json`, evitando reprocessamento futuro.

### 6. Módulo 03 — Reencode AV1 (Busca Nativa VMAF) + Opus no Google Colab (ou Linux local)
1. Crie `Animes/.env` no seu Google Drive contendo a mesma senha usada no Módulo 01:
   ```dotenv
   ANIME_CRYPTO_PASSPHRASE=sua-senha-forte-aqui
   ```
2. Abra [`03_reencode_colab/colab_reencode.ipynb`](03_reencode_colab/colab_reencode.ipynb) no Google Colab e execute as células em ordem (ou execute `python3 03_reencode_colab/main.py` diretamente em um Linux local).
3. Para cada `.tar.gpg` em `Animes/original/`:
   - Exibe resumo de hardware (CPU, RAM, GPU e espaço livre), raio-X do anime e estimativa dinâmica de tempo.
   - Executa busca binária nativa de CRF (`libsvtav1` 10-bit `yuv420p10le`, `preset=4`, `tune=0`, CRF `14..35`, piso VMAF harmônico `>= 95` e piso `P5 >= 93` em todas as amostras de `15%` × `12s`, limite `95%`) e `ffmpeg` com progresso em tempo real, convertendo áudio para **Opus** (`160k` stereo / `256k` 5.1+) e preservando legendas, fontes embutidas, capítulos e arquivos auxiliares.
   - Salva **checkpoint criptografado por episódio** em `Animes/.checkpoint_reencode/` para retomar automaticamente caso a sessão do Colab caia.
   - Grava o `.tar.gpg` + `.meta.json` final em `Animes/reencodados/` apenas se houver ganho real (`>= 1%` por padrão); caso contrário, registra `<Anime>.nao_compensou.json` com o motivo exato.
   - Atualiza os relatórios consolidados `Animes/reencodados/relatorio_reencode.md` e `relatorio_reencode.json`.

### 7. Módulo 05 — Baixar animes reencodados (1 episódio, todos ou comparação)
```bash
# Modo interativo: lista Animes/reencodados, escolhe o anime e 1 episódio, todos ou comparação
python3 05_download_reencodados/main.py

# Ou direto via CLI:
python3 05_download_reencodados/main.py --listar
python3 05_download_reencodados/main.py --anime "Frieren" --episodio 1
python3 05_download_reencodados/main.py --anime "Frieren" --comparar 1
python3 05_download_reencodados/main.py --anime "Frieren" --todos
```
- Baixa e descriptografa em **streaming direto** (`Google Drive → gpg → extração`) para `05_download_reencodados/animes_baixados/<Anime>/`, sem gravar o `.tar.gpg` no disco.
- Ao baixar apenas **1 episódio** (ou usar `--comparar`, que baixa original + reencodado lado a lado em `comparacao/` com sufixos `__ORIGINAL` e `__REENCODADO`), interrompe o download assim que o arquivo é extraído para economizar banda e tempo; ao baixar **todos**, valida GPG MDC + tamanho + MD5/SHA-256 ao final.

## Documentação dos Módulos

- [01_empacotar_criptografar/README.md](01_empacotar_criptografar/README.md)
- [02_upload_google_drive/README.md](02_upload_google_drive/README.md)
- [03_reencode_colab/README.md](03_reencode_colab/README.md)
- [04_limpeza_local/README.md](04_limpeza_local/README.md)
- [05_download_reencodados/README.md](05_download_reencodados/README.md)

## Testes

```bash
python3 -m unittest discover -s tests -v
```
