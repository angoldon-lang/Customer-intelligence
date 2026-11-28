#!/usr/bin/env bash
# Estrae il certificato radice con cui il proxy firma quello del sito, e
# spiega come installarlo.
#
# Normalmente non serve: lo stesso file si scarica da Impostazioni >
# Certificato HTTPS. Questo script e' la via alternativa per quando la
# dashboard non e' ancora raggiungibile, o per distribuire il file ai
# colleghi senza fargli aprire la dashboard.
#
#   ./scripts/certificato-ca.sh [cartella-di-destinazione]
#
# Va eseguito nella cartella del progetto, con lo stack avviato.

set -euo pipefail

DESTINAZIONE="${1:-.}"
FILE="$DESTINAZIONE/customer-intelligence-ca.crt"

if ! docker compose ps --services --filter status=running 2>/dev/null | grep -qx proxy; then
    echo "Il servizio 'proxy' non risulta in esecuzione."
    echo "Avvialo con 'docker compose up -d', poi riprova."
    echo
    echo "Se usi la variante dietro un reverse proxy tuo, questo certificato"
    echo "non esiste: il certificato lo gestisce il proxy che hai gia'."
    exit 1
fi

docker compose cp \
    proxy:/data/caddy/pki/authorities/local/root.crt \
    "$FILE" > /dev/null

echo "Certificato salvato in: $FILE"
echo

if command -v openssl > /dev/null; then
    echo "Emesso da:"
    openssl x509 -in "$FILE" -noout -subject | sed 's/^/  /'
    echo "Valido fino al:"
    openssl x509 -in "$FILE" -noout -enddate | sed 's/notAfter=/  /'
    echo "Impronta (per verificare che sia lo stesso file, se lo mandi a qualcuno):"
    openssl x509 -in "$FILE" -noout -fingerprint -sha256 | sed 's/^/  /'
    echo
fi

cat <<'ISTRUZIONI'
Come installarlo
----------------
macOS    doppio clic sul file, si apre Accesso Portachiavi: scegli il
         portachiavi "Sistema". Poi doppio clic sul certificato appena
         aggiunto, apri "Attendibilita'" e imposta "Fidati sempre".

Windows  doppio clic, "Installa certificato", "Computer locale",
         "Colloca tutti i certificati nel seguente archivio",
         "Autorita' di certificazione radice attendibili".

Linux    sudo cp customer-intelligence-ca.crt /usr/local/share/ca-certificates/
         sudo update-ca-certificates

Firefox  usa un archivio suo, separato da quello del sistema:
         Impostazioni > Privacy e sicurezza > Certificati >
         Mostra certificati > Autorita' > Importa.

Va fatto una volta sola: questo certificato dura dieci anni. Quelli del
sito si rinnovano da soli ogni dodici ore e restano firmati da questo,
quindi non c'e' niente da ripetere.
ISTRUZIONI
