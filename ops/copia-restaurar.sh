#!/bin/sh
# Restaura uma cópia num Social que ainda não foi usado (volume vazio).
# Uso: sh ops/copia-restaurar.sh arquivo
set -eu
# SOCIAL_IDIOMA=en no ambiente ou no .env: as mensagens saem em inglês.
idioma=${SOCIAL_IDIOMA:-$(sed -n 's/^SOCIAL_IDIOMA=//p' "$(dirname "$0")/../.env" 2>/dev/null | tail -n 1)}
diz() { if [ "$idioma" = en ]; then printf '%s' "$2"; else printf '%s' "$1"; fi >&2; }
fala() { diz "$1" "$2"; echo >&2; }
[ -r "${1:-}" ] || { fala "Diga qual é o arquivo da cópia: sh ops/copia-restaurar.sh arquivo" "Name the backup file: sh ops/copia-restaurar.sh file"; exit 1; }
case $1 in /*) origem=$1 ;; *) origem=$PWD/$1 ;; esac
cd "$(dirname "$0")/.."

diz 'Senha da cópia (Enter se não tem): ' 'Backup password (press Enter if it has none): '
trap 'stty echo 2>/dev/null || true' EXIT INT TERM
stty -echo 2>/dev/null || true
IFS= read -r senha || true
stty echo 2>/dev/null || true
echo >&2

{ printf '%s\n' "$senha"; cat "$origem"; } | docker compose run --rm -T --no-deps --build painel python -m app.cli copia-restaurar
fala "Agora suba o painel: docker compose up --build --detach --wait" "Now start the dashboard: docker compose up --build --detach --wait"
