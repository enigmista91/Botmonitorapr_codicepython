# Odoo 18.0 Demo Repository — Nexapp PR Bot & Runbot

Repository dimostrativo pronto all'uso per collaudare **Odoo PR Bot** (`enigmista91/Botmonitorapr_codicepython`) su **Odoo 18.0**.

## Cosa include
- **`nexapp_demo_task`**: modulo Odoo `18.0` completo, installabile, conforme agli standard OCA/Odoo 18 (`<list>`, `<chatter/>`, `_compute_display_name`, `ir.model.access.csv`, record demo).
- **`.github/workflows/odoo-bot.yml`**: workflow GitHub Actions già configurato per review automatica, label OCA e comandi `/ocabot`.
- **`.pre-commit-config.yaml`**: configurazione `pre-commit` con `ruff` + `odoo-pr-bot`.

## Come testarlo su GitHub
1. Crea un repository vuoto su GitHub (con branch principale `18.0`) e carica questi file.
2. Verifica che nelle impostazioni del repo (**Settings -> Actions -> General -> Workflow permissions**) sia attivo **Read and write permissions**.
3. Apri una Pull Request verso `18.0` modificando `nexapp_demo_task`:
   - Il bot eseguirà la review statica, aggiungerà le label (`18.0`, `needs review`) e menzionerà `@enigmista91`.
4. Scrivi nei commenti della PR:
   - `/ocabot runbot` -> avvia Odoo 18.0 + PostgreSQL con `nexapp_demo_task` già installato e pubblica il link HTTPS per la review funzionale!
   - `/ocabot rebase` -> esegue il rebase su `18.0`.
   - `/ocabot bump patch` -> incrementa `18.0.1.0.0` -> `18.0.1.0.1`.
   - `/ocabot merge patch` -> esegue il merge con bump automatico.
