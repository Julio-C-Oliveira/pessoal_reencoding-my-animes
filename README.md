# Reencoding My Animes

Pipeline modular em Python 3 para empacotar, criptografar, enviar ao Google Drive e reencodar coleções de animes economizando espaço em disco.

## Estrutura do Repositório

```text
pessoal_reencoding-my-animes/
├── 01_empacotar_criptografar/   # Módulo 01: .tar puro (sem compressão) + GPG AES-256 em streaming
├── 02_upload_google_drive/      # Módulo 02: Upload resumível para Google Drive (Animes/original)
│   ├── entrada/                 # Saída padrão do Módulo 01 / fila de upload do Módulo 02
│   ├── enviados/                # Arquivos locais movidos após confirmação + MD5 no Google Drive
│   └── state/                   # token.json (OAuth) e sessions.json (retomada de upload)
├── 03_reencode_colab/           # Módulo 03: Reencode AV1 (ab-av1) + Opus no Google Colab -> Animes/reencodados
├── 04_limpeza_local/            # Módulo 04: Limpeza segura de originais + .tar.gpg após confirmar no Drive
├── registro/                    # Registro local permanente (historico_envios.json + metas arquivados)
├── shared/                      # Utilitários compartilhados (.env, config JSON, logging)
├── config/
│   ├── pastas.example.json      # Modelo de configuração (versionado)
│   ├── pastas.json              # Lista ativa de pastas a processar (local, no .gitignore)
│   └── historico/               # Histórico automático dos JSONs já concluídos com sucesso
├── tests/                       # Testes automatizados (unittest)
├── requirements.txt             # Dependências do Módulo 02 (Google Drive OAuth + requests)
├── .env.example                 # Modelo de variáveis de ambiente
└── .gitignore
```

## Pré-requisitos

- Python 3.10+
- `tar` (GNU tar) e `gpg` (GnuPG 2.x) — usados pelo Módulo 01 (sem dependências Python externas)
- Dependências de `requirements.txt` em um `.venv` — usadas pelo Módulo 02 (`google-auth`, `google-auth-oauthlib`, `requests`)

## Fluxo Completo (Módulo 01 → Módulo 02)

### 1. Preparar ambiente e credenciais
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp config/pastas.example.json config/pastas.json
```
Edite `.env` (definindo `ANIME_CRYPTO_PASSPHRASE`, `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` — pode reaproveitar os do `pessoal_backup-disco-servidor`) e edite `config/pastas.json` com as pastas dos animes.

### 2. Autorizar o Google Drive (apenas 1 vez)
```bash
python3 02_upload_google_drive/main.py auth
```

### 3. Módulo 01 — Empacotar e criptografar
```bash
python3 01_empacotar_criptografar/main.py --dry-run
python3 01_empacotar_criptografar/main.py
```
Os pacotes `.tar.gpg` e `.meta.json` são gravados em `02_upload_google_drive/entrada/`.

### 4. Módulo 02 — Upload para `Animes/original` no Google Drive
```bash
python3 02_upload_google_drive/main.py status
python3 02_upload_google_drive/main.py upload --dry-run
python3 02_upload_google_drive/main.py upload
```
Após confirmar cada arquivo no Google Drive (tamanho + MD5), ele é movido para `02_upload_google_drive/enviados/`.

## Documentação dos Módulos

- [01_empacotar_criptografar/README.md](01_empacotar_criptografar/README.md)
- [02_upload_google_drive/README.md](02_upload_google_drive/README.md)
- [03_reencode_colab/README.md](03_reencode_colab/README.md)
- [04_limpeza_local/README.md](04_limpeza_local/README.md)

## Testes

```bash
python3 -m unittest discover -s tests -v
```
