# Módulo 04 — Limpeza Local Segura (Pós-Upload)

Remove localmente as **pastas originais dos animes** e os **`.tar.gpg` locais** que já foram enviados com sucesso para o Google Drive, mantendo um **registro local permanente** em `registro/historico_envios.json` para que itens já limpos nunca sejam processados novamente.

## Proteções de Segurança

1. **Modo simulação por padrão**: rodar `python3 04_limpeza_local/main.py` **não apaga nada** — apenas sincroniza o registro, reconfirma os arquivos no Google Drive e mostra o que seria removido e quantos GB seriam liberados.
2. **Reconfirmação no Google Drive**: antes de aprovar qualquer exclusão, consulta o `drive_file_id` na API do Drive e confirma que o arquivo ainda existe, **não** está na lixeira e bate **tamanho + MD5** (pode pular com `--sem-verificar-drive`).
3. **Confirmação explícita**: para apagar de verdade, exige `--executar` e digitar `SIM` no terminal (ou `--executar --sim` para automação).
4. **Registro permanente (`registro/historico_envios.json`)**:
   - Todo upload do Módulo 02 já grava automaticamente o item com `status: "enviado"`.
   - Itens enviados anteriormente (já presentes em `02_upload_google_drive/enviados/*.meta.json`) são importados automaticamente na primeira execução.
   - Após remover o `.tar.gpg` e a pasta original, o item é marcado como `status: "limpo"` (com data e espaço liberado) e o `.meta.json` leve é arquivado em `registro/metas/`. Nas execuções seguintes, o script pula automaticamente tudo o que já está `"limpo"`.
5. **Trava contra caminhos críticos**: recusa remover `/`, `$HOME`, o próprio repositório, diretórios-pai do repositório ou links simbólicos.

## Como usar

```bash
# 1. Ver o histórico completo do registro local (pendentes vs já limpos)
python3 04_limpeza_local/main.py --status

# 2. Simular limpeza (reconfirma integridade no Google Drive, sem apagar nada)
python3 04_limpeza_local/main.py

# 3. Executar a limpeza real (pede digitar 'SIM' antes de deletar)
python3 04_limpeza_local/main.py --executar

# Limpar apenas um anime específico:
python3 04_limpeza_local/main.py --apenas "Frieren" --executar
```
